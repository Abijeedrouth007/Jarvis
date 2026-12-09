# Jarvis — ElevenLabs Voice Virtual Assistant

Based on the Codédex tutorial: [Create a Voice Virtual Assistant with ElevenLabs](https://www.codedex.io/projects/create-a-voice-virtual-assistant-with-elevenlabs).

## Project Layout

```text
Jarvis/
├── voice_assistant.py       # Main CLI entrypoint (voice, --text, --check, --mode)
├── evals.py                 # Automated security & tool-calling eval scorecard
├── jarvis/
│   ├── core/                # Memory (SQLite+FTS5), tools, fast-path, trace, audio cues
│   ├── channels/            # Gemini Live, Telegram bridge, wake-word standby
│   ├── integrations/        # Google Auth/Calendar/Tasks, weather & web research
│   └── pc/                  # Windows PC control, vision/clipboard, cursor control
├── tests/                   # Offline unit test suite
├── data/                    # Local SQLite memory DB & JSON backup (gitignored)
├── logs/                    # Trace & error logs (gitignored)
├── requirements.txt         # Python dependencies
├── .env / .env.example      # API keys & runtime config (.env is gitignored)
└── credentials.json / token.json  # Google OAuth credentials (gitignored)
```

## Setup Steps

### 1. Create an ElevenLabs Agent
1. Sign up or log in at [elevenlabs.io](https://elevenlabs.io).
2. Open **Conversational AI** and create a new agent (you can start from a blank template or preset).
3. Go to your agent's **Security** tab and enable overrides for:
   - **First message**
   - **System prompt**
4. Copy your **Agent ID** from the agent page.
5. Go to your profile/API keys section and create an **API Key**.

### 2. Add Your Credentials
Open `.env` and replace the placeholder values (no spaces around `=`):

```env
AGENT_ID=your_actual_agent_id
API_KEY=your_actual_api_key
```

### 3. Install Dependencies
Create a virtual environment (recommended) and install the required packages:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

### 4. Customize & Run
Edit `user_name` and `schedule` in `voice_assistant.py` to personalize your assistant, then run:

```powershell
python voice_assistant.py
```

Speak into your microphone to talk with your assistant. Press `Ctrl+C` to stop.
