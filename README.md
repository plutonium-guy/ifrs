# local server
python manage.py runserver

## Lease Extraction Console (UI)

After starting the server, open the lease upload & field-extraction UI at:

	http://127.0.0.1:8000/api/lease/console

Upload a lease document (PDF, DOCX, image or TXT) and the console displays every
extractable field — header fields, payment elements, options and indexation
clauses — showing "Not extracted" for any field the extractor could not populate.
