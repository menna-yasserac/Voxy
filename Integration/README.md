# VOXY Integrated Assistant

Integrated VOXY project combining the latest Business Mode, Desktop/Screen Control, OCR, and Firefox automation from `voxy_new/updated` with the audio, wake-word, name/number resolution, PDF scroll, and command caching enhancements from `Menna`.

## Setup & Installation

```bash
cd ~/Downloads/Integration
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and set GROQ_API_KEY
```

## Running VOXY

```bash
python3 app.py
```

## Running Tests

```bash
python3 tests_voxy_business.py
python3 tests_voxy_desktop.py
python3 tests_voxy_firefox.py
python3 tests_voxy_upgrade.py
```
