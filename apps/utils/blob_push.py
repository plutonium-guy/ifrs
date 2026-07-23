import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Optional, Union
from urllib.parse import parse_qs

from azure.core.credentials import TokenCredential
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceNotFoundError,
)
from azure.identity import ClientSecretCredential, DefaultAzureCredential
from azure.keyvault.secrets import SecretClient
from azure.storage.blob import BlobServiceClient, ContentSettings

from config.settings import settings


@dataclass
class BlobConfig:
    """Configuration for Azure Blob upload (defaults sourced from settings)."""

    key_vault_url: str = settings.AZURE_KEY_VAULT_URL
    sas_secret_name: str = settings.AZURE_BLOB_SAS_SECRET_NAME
    storage_account_name: str = settings.AZURE_STORAGE_ACCOUNT_NAME
    container_name: str = settings.AZURE_BLOB_CONTAINER_NAME

    @property
    def account_url(self) -> str:
        return f"https://{self.storage_account_name}.blob.core.windows.net"


def _ensure_azure_cli_on_path() -> None:
    """Make sure ``az`` is discoverable on PATH for AzureCliCredential.

    When azure-cli is installed inside this project's virtualenv (as a pip
    package, per requirements.txt) its ``az``/``az.bat`` shim lives in the
    venv's ``Scripts`` (Windows) / ``bin`` (POSIX) directory. That directory
    is only on PATH while the venv is *activated* in the current shell — if
    the app is launched from a shell where it wasn't activated (e.g. a task
    runner, VS Code "Run" button, or a plain ``python manage.py runserver``
    invoked from outside the venv's activated shell), ``DefaultAzureCredential``'s
    ``AzureCliCredential`` step reports "Azure CLI not found on path" even
    though ``az login`` has already been done. Prepending
    ``sys.exec_prefix`` (the venv root) + the platform script dir fixes this
    for the current process without requiring the user to activate the venv
    or edit their system PATH.
    """
    scripts_dir = "Scripts" if os.name == "nt" else "bin"
    venv_scripts = os.path.join(sys.exec_prefix, scripts_dir)
    current_path = os.environ.get("PATH", "")
    if venv_scripts and venv_scripts not in current_path.split(os.pathsep):
        os.environ["PATH"] = venv_scripts + os.pathsep + current_path


class AzureCredentialProvider:
    """Resolves the Azure credential to use for authentication."""

    def get_credential(self) -> TokenCredential:
        """
        Build Azure credential with this priority:
        1) Service Principal from environment variables
        2) DefaultAzureCredential fallback (Azure CLI, managed identity, etc.)
        """
        _ensure_azure_cli_on_path()
        tenant_id = os.getenv("AZURE_TENANT_ID")
        client_id = os.getenv("AZURE_CLIENT_ID")
        client_secret = os.getenv("AZURE_CLIENT_SECRET")

        if tenant_id and client_id and client_secret:
            print("Using Service Principal authentication.")
            return ClientSecretCredential(
                tenant_id=tenant_id,
                client_id=client_id,
                client_secret=client_secret,
            )

        print("Using DefaultAzureCredential authentication.")
        return DefaultAzureCredential()


class KeyVaultSecretResolver:
    """Retrieves secrets (such as the SAS token) from Azure Key Vault."""

    def __init__(
        self,
        key_vault_url: str,
        credential_provider: Optional[AzureCredentialProvider] = None,
    ) -> None:
        self._key_vault_url = key_vault_url
        self._credential_provider = credential_provider or AzureCredentialProvider()

    def get_sas_token(self, secret_name: str) -> str:
        """Retrieve the Blob Storage SAS token from Azure Key Vault."""
        secret_client = SecretClient(
            vault_url=self._key_vault_url,
            credential=self._credential_provider.get_credential(),
        )

        sas_token = secret_client.get_secret(secret_name).value

        if not sas_token:
            raise ValueError(f"Key Vault secret '{secret_name}' is empty.")

        # If the secret was stored as a full URL, keep only the query string.
        if sas_token.startswith("http"):
            sas_token = sas_token.split("?", 1)[-1]

        # Azure SDK accepts the SAS token without a leading '?'
        return sas_token.lstrip("?")


class SasValidationError(RuntimeError):
    """Raised when the SAS token cannot support a blob upload."""


def validate_sas(sas_token: str) -> None:
    """Fail fast if the SAS clearly cannot create/write blob objects.

    Checks the permissions (sp), and for account SAS the service (ss) and
    resource types (srt). Service SAS tokens omit ss/srt, so those are only
    enforced when present.
    """
    q = parse_qs(sas_token)
    perms = q.get("sp", [""])[0]
    services = q.get("ss", [None])[0]
    res_types = q.get("srt", [None])[0]

    problems = []

    # Need create OR write to upload a blob.
    if not ({"c", "w"} & set(perms)):
        problems.append(
            f"permissions sp='{perms}' lack create/write (need 'c' and 'w')"
        )

    # Account SAS: must include blob service and object-level resource type.
    if services is not None and "b" not in services:
        problems.append(f"services ss='{services}' does not include blob ('b')")
    if res_types is not None and "o" not in res_types:
        problems.append(
            f"resource types srt='{res_types}' does not include object ('o')"
        )

    if problems:
        raise SasValidationError(
            "SAS token cannot upload blobs: " + "; ".join(problems)
        )


class BlobUploader:
    """Uploads local files to an Azure Blob Storage container."""

    def __init__(
        self,
        config: Optional[BlobConfig] = None,
        secret_resolver: Optional[KeyVaultSecretResolver] = None,
    ) -> None:
        self._config = config or BlobConfig()
        self._secret_resolver = secret_resolver or KeyVaultSecretResolver(
            key_vault_url=self._config.key_vault_url
        )
        self._blob_service_client: Optional[BlobServiceClient] = None

    def _get_blob_service_client(self) -> BlobServiceClient:
        """Lazily create and cache the BlobServiceClient."""
        if self._blob_service_client is None:
            sas_token = self._secret_resolver.get_sas_token(
                self._config.sas_secret_name
            )
            validate_sas(sas_token)
            self._blob_service_client = BlobServiceClient(
                account_url=self._config.account_url,
                credential=sas_token,
            )
        return self._blob_service_client

    def ensure_container(self) -> None:
        """Verify the target container exists (creating it if permitted)."""
        container_client = self._get_blob_service_client().get_container_client(
            self._config.container_name
        )
        if not container_client.exists():
            print(
                f"Container '{self._config.container_name}' not found; "
                "attempting to create it."
            )
            container_client.create_container()

    @staticmethod
    def _build_blob_name(file_name: str, blob_folder: str) -> str:
        folder = blob_folder.strip("/")
        name = Path(file_name).name
        return f"{folder}/{name}" if folder else name

    def upload_data(
        self,
        data: Union[bytes, BinaryIO],
        file_name: str,
        blob_folder: str = "",
        content_type: str = "application/octet-stream",
        overwrite: bool = True,
    ) -> str:
        """Upload raw bytes / a binary stream to the blob container.

        This is the core method used both by :meth:`upload_file` and by the
        REST endpoint (which receives an in-memory upload).
        """
        blob_name = self._build_blob_name(file_name, blob_folder)

        blob_client = self._get_blob_service_client().get_blob_client(
            container=self._config.container_name,
            blob=blob_name,
        )

        try:
            blob_client.upload_blob(
                data=data,
                overwrite=overwrite,
                content_settings=ContentSettings(content_type=content_type),
            )
        except ResourceNotFoundError as error:
            raise RuntimeError(
                f"Container '{self._config.container_name}' does not exist. "
                "Create it or call ensure_container() first."
            ) from error
        except ClientAuthenticationError as error:
            raise RuntimeError(
                "SAS authentication failed. Check the token's signature, "
                "start/expiry times (st/se), and clock skew."
            ) from error
        except HttpResponseError as error:
            if error.status_code == 403:
                raise RuntimeError(
                    "403 from Blob Storage. Usual causes: SAS lacks "
                    "create/write, resource types too narrow (srt), token "
                    "expired, or the storage-account firewall is blocking "
                    "this network."
                ) from error
            raise

        blob_url = blob_client.url.split("?")[0]
        print(f"File uploaded successfully: {blob_url}")
        return blob_url

    def upload_file(
        self,
        local_file_path: str,
        blob_folder: str,
        content_type: str = "text/csv",
        overwrite: bool = True,
    ) -> str:
        """Upload a local file to a folder inside an Azure Blob container."""
        local_file = Path(local_file_path)

        if not local_file.is_file():
            raise FileNotFoundError(
                f"Local file does not exist: {local_file.resolve()}"
            )

        with local_file.open("rb") as file_data:
            return self.upload_data(
                data=file_data,
                file_name=local_file.name,
                blob_folder=blob_folder,
                content_type=content_type,
                overwrite=overwrite,
            )


def main_blob() -> None:
    uploader = BlobUploader()
    uploader.ensure_container()
    uploader.upload_file(
        local_file_path="data/sample.csv",
        blob_folder="cnc15/",
        overwrite=True,
    )
