# Rusti AI Calling Assistant

Standalone AI-powered voice calling service for the Rusti marketplace.

## Project Structure

```text
rusti-ai-calling/
  backend/
    app/
      api/        # FastAPI health & SmallWebRTC signaling endpoints
      agents/     # Rusti AI voice agent prompts & language configs
      pipeline/   # Pipecat SmallWebRTC + Sarvam + LLM voice pipeline
      services/   # Sarvam STT/TTS and LLM service factories
      telephony/  # Exotel telephony & audio streaming (Phase 6+)
      database/   # SQLAlchemy models and session management (Phase 8)
      schemas/    # Pydantic request/response schemas
      config/     # Environment-driven configuration
    tests/        # Automated test suite
    main.py
    requirements.txt
    .env.example
  frontend/       # Next.js + TypeScript + Tailwind CSS voice console
    app/
    components/
    lib/
    public/
  README.md
```

## Phase 1 & Phase 2 Setup

### Backend (`rusti-ai-calling/backend`)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
```

Set `SARVAM_API_KEY` in `backend/.env` (and `LLM_PROVIDER=sarvam` or `openai`/`google` with `LLM_API_KEY`).

Run backend:

```powershell
uvicorn main:app --reload --host 0.0.0.0 --port 8000
```

Run backend tests:

```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

### Frontend (`rusti-ai-calling/frontend`)

```powershell
npm.cmd install
Copy-Item .env.example .env.local
npm.cmd run dev
```

Open `http://localhost:3000` in your browser to test the Rusti AI real-time WebRTC voice agent.
