from __future__ import annotations

import os
from typing import Any

import httpx
from beartype import beartype
from loguru import logger
from dotenv import load_dotenv

load_dotenv()

from .models import (
    CaseApiResponse,
    GetAttachmentIn,
    GetCaseIn,
    UpdateCaseIn,
)

# Base path for the GSK Finance Case scripted REST API.
CASE_API_BASE_PATH = "/api/x_gskgs_gsf_case_1/gsk_api_finance_case"


@beartype
class ServiceNowTableApiAsyncClient:
    """Async client for the ServiceNow Table API."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 30.0,
        verify_ssl: bool = True,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._verify_ssl = verify_ssl
        self._auth: tuple[str, str] | None = None
        self._client: httpx.AsyncClient | None = None
            

        self._headers: dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }


    async def __bearer_token_auth(self) -> None:
        """Set the Authorization header for Bearer token authentication."""
        username: str | None = os.getenv("SERVICE_NOW_CLIENT_ID")
        password: str | None = os.getenv("SERVICE_NOW_CLIENT_SECRET")
        grant_type = "client_credentials"
        # generate bearer token using client credentials flow https://gskdev.service-now.com/oauth_token.do
        token_url = f"{self._base_url}/oauth_token.do"
        data = {
            "grant_type": grant_type,
            "client_id": username,
            "client_secret": password,
        }

        async with httpx.AsyncClient() as client:
            response = await client.post(token_url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
            response.raise_for_status()
            token = response.json().get("access_token")
            print(token)
            if token:
                logger.info("Successfully obtained bearer token from ServiceNow")
                self._headers["Authorization"] = f"Bearer {token}"

    async def __aenter__(self) -> ServiceNowTableApiAsyncClient:
        await self._ensure_client()
        await self.__bearer_token_auth()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                timeout=self._timeout,
                verify=self._verify_ssl,
            )
            logger.info("ServiceNow async client initialized for {}", self._base_url)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None
            logger.info("ServiceNow async client closed")

    @staticmethod
    def _clean_query(model: Any) -> dict[str, Any]:
        return model.model_dump(exclude_none=True, by_alias=True)

    @staticmethod
    def _clean_body(model: Any) -> dict[str, Any]:
        return model.model_dump(exclude_none=True, by_alias=True)

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        client = await self._ensure_client()
        logger.info("{} {} | params={} | has_body={}", method, path, params, json_body is not None)

        response = await client.request(method=method, url=path, headers=self._headers, params=params, json=json_body)

        if response.is_error:
            logger.error(
                "ServiceNow request failed: {} {} -> {} | body={}",
                method,
                path,
                response.status_code,
                response.text,
            )
            response.raise_for_status()

        logger.info("ServiceNow response: {} {} -> {}", method, path, response.status_code)

        if not response.content:
            return {}

        try:
            payload = response.json()
        except ValueError:
            logger.warning("Non-JSON response received for {} {}", method, path)
            return {}

        if not isinstance(payload, dict):
            return {"result": payload}
        return payload
   
    # ------------------------------------------------------------------
    # GSK Finance Case API — retrieve / update Finance cases for ORO.
    # Namespace: x_gskgs_gsf_case_1 / gsk_api_finance_case
    # ------------------------------------------------------------------

    @beartype
    async def get_case(self, request: GetCaseIn | None = None) -> CaseApiResponse:
        """GET .../getcase — retrieve finance cases with optional filters."""
        request = request or GetCaseIn()
        path = f"{CASE_API_BASE_PATH}/getcase"
        payload = await self._request_json(
            "GET",
            path,
            params=self._clean_query(request.query),
        )
        return CaseApiResponse.model_validate(payload)

    @beartype
    async def get_attachment(self, request: GetAttachmentIn) -> CaseApiResponse:
        """GET .../getattachment — retrieve attachments for a case."""
        path = f"{CASE_API_BASE_PATH}/getattachment"
        payload = await self._request_json(
            "GET",
            path,
            params=self._clean_query(request.query),
        )
        return CaseApiResponse.model_validate(payload)

    @beartype
    async def update_case(self, request: UpdateCaseIn) -> CaseApiResponse:
        """PUT .../updatecase — update an existing finance case."""
        path = f"{CASE_API_BASE_PATH}/updatecase"
        payload = await self._request_json(
            "PUT",
            path,
            json_body=self._clean_body(request.body),
        )
        return CaseApiResponse.model_validate(payload)
