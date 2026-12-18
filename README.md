# ИГРУЛЯ — Backend

Backend API for the ИГРУЛЯ online store.

[Frontend repository](https://github.com/semiglaz/igrulya-frontend) · [GitHub profile](https://github.com/semiglaz)

## Overview

The service is built with **FastAPI** and **SQLAlchemy 2.0**. It exposes versioned API routes and uses PostgreSQL through the async `asyncpg` driver.

The current application entry point registers API modules for:

- Authentication and customer accounts
- Product catalog and cart
- Checkout and payment processing
- Fulfillment and shipping integrations
- Administrative operations: orders, customers, finance, refunds, audit and loyalty
- Addresses and health checks

The application also includes a Telegram notification worker and a media endpoint with access checks for unpublished review attachments.

## Tech stack

| Area | Technology |
| --- | --- |
| Language | Python 3.12 |
| API | FastAPI |
| Database | PostgreSQL |
| ORM | SQLAlchemy 2.0 (async) |
| Database migrations | Alembic |
| Database driver | asyncpg |
| Validation and settings | Pydantic Settings |
| ASGI server | Uvicorn |
| Containers | Docker |
| Deployment configuration | Amvera |

## Project structure

```text
.
├── alembic/             # Database migrations
├── app/
│   ├── api/             # API routers
│   ├── core/            # Application configuration and core utilities
│   ├── models/          # Database models
│   ├── notifications/   # Telegram notification worker
│   ├── schemas/         # API schemas
│   ├── services/        # Business logic
│   ├── static/          # Static assets
│   ├── db.py            # Async database engine and sessions
│   └── main.py          # FastAPI application
├── scripts/
├── Dockerfile
├── amvera.yaml
├── alembic.ini
└── requirements.txt
```

## Local development

Requirements: Python 3.12+ and a reachable PostgreSQL instance.

1. Clone the repository:

   ```bash
   git clone https://github.com/semiglaz/igrulya-backend.git
   cd igrulya-backend
   ```

2. Create and activate a virtual environment:

   ```bash
   python3.12 -m venv .venv
   source .venv/bin/activate
   ```

3. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

4. Create a local `.env` file. At minimum, configure the required settings:

   ```dotenv
   DATABASE_URL=postgresql+asyncpg://USER:PASSWORD@HOST:5432/DATABASE
   JWT_SECRET_KEY=replace-with-a-long-random-secret
   ```

   Configure payment, delivery, SMTP, Telegram and CORS settings as required by your environment. Keep real credentials out of Git.

5. Apply database migrations:

   ```bash
   alembic upgrade head
   ```

6. Start the API:

   ```bash
   uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
   ```

The root endpoint returns service status. Interactive API documentation is available at `/docs` when the service is running.

## Docker

Build and run the container:

```bash
docker build -t igrulya-backend .
docker run --rm -p 8000:8000 --env-file .env igrulya-backend
```

The container runs Uvicorn as a non-root user and exposes port `8000`.

## Configuration and security

- Runtime configuration is loaded from environment variables and a local `.env` file.
- Never commit `.env`, access tokens, private keys or provider credentials.
- Use a unique, high-entropy `JWT_SECRET_KEY` outside local development.
- Configure `CORS_ALLOWED_ORIGINS` explicitly for the deployment environment.
- Persistent media storage is configured separately from the application image.

## Development notes

- Keep schema changes in Alembic migrations.
- Keep secrets in the deployment secret store or environment configuration.
- Run tests and validate migrations before deploying changes.
- Do not use production credentials or customer data in local development.

---

Maintained as part of the ИГРУЛЯ project.

## MAX support

See [MAX support setup](docs/max-support.md).
