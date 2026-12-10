# Project Title
Full-Stack Data Migration Application
SureShift

## Description
SureShift is system-to-system migration engine that connects directly to your CRMs, maps and migrate the data intelligently.

##  Tech Stack
- **Frontend:** Angular
- **Backend (Main):** Python

##  Project Structure
├── Frontend/          # Angular client application and Nginx reverse proxy
└── Python-Service/    # FastAPI migration backend

##  Prerequisites
Make sure you have the following installed on your local machine:
- [Angular CLI](https://angular.io/cli) (`npm install -g @angular/cli`)
- [Python 3.8+](https://www.python.org/)

## Installation

Before running the application, install the dependencies for each part of the stack.

1. Frontend
cd Frontend
npm install

2. PYTHON
cd ..\Python-Service
python -m pip install -r requirements.txt

## Running the Application
1. FRONTEND: ng serve
2. PYTHON(Linux): uvicorn app.main:app --reload --port 8000
3. PYTHON(Windows): py -m uvicorn app.main:app --reload --port 8000   
py -m uvicorn app.main:app --reload --port 8000 --ws-max-size 786432000

4. ollama pull mxbai-embed-large

## Running the Ollama
ollama pull mxbai-embed-large

## Local environment and session security

Copy `Python-Service/.env.example` to `Python-Service/.env` and add your local Supabase and CRM OAuth settings.
Do not commit `.env` or paste its values into tickets, logs, or chat. The Compose setup requires this file.

Browser sessions use HttpOnly access/refresh cookies. For local development, the API allows the local Angular
origins and the cookies are not marked Secure because the local server uses HTTP. Production must use HTTPS,
set `ENVIRONMENT=production`, and provide `ALLOWED_ORIGINS` as a comma-separated list of exact HTTPS frontend
origins. Production cookies are Secure by default; do not disable `COOKIE_SECURE`.

The production Angular build uses relative `/api` and `/ws` paths. The included Nginx configuration proxies these
to the private Python service, adds browser security headers, avoids logging query strings, and applies edge
rate limits to login, refresh, and MFA verification. The Python rate limiter is process-local; use the cloud
gateway/WAF rate limits as well when deploying multiple workers or replicas.

### Optional authenticator MFA

Users can enroll a TOTP authenticator from the account menu under **Multi-factor authentication**. Accounts with
a verified factor must enter a current authenticator code after their password at login. Accounts without a factor
keep the existing password-only login until they choose to enroll. Supabase access and refresh tokens remain in
HttpOnly cookies; the short-lived pre-verification session is restricted to MFA endpoints, and protected API
requests require an AAL2 token whenever the verified Supabase user has a TOTP factor.
Ensure the TOTP factor type is enabled in the Supabase project's Auth MFA settings.

## Container Application
docker build -t test-backend .
docker run -p 3000:3000 test-backend


1. To build and start everything at once:-  docker-compose up --build
2. To run them in the background:- docker-compose up -d --build
3. To stop and remove all of them at once:- docker-compose down