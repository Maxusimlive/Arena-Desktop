# Arena Desktop gateway relay (Hugging Face Spaces)

A tiny WebSocket relay that gives the Agent Gateway a **stable public address**
with no tunnel binary and no inbound ports: the desktop dials out to your
Space, and the agent talks to `https://<your-space>.hf.space/_relay/gw/<key>/…`.

## Deploy once (free, ~3 minutes)

1. Sign in at [huggingface.co](https://huggingface.co) → **New Space**.
2. Name it anything (e.g. `arena-relay`), SDK: **Docker**, template:
   **Blank**, Space hardware: **CPU Basic (free)**.
3. In the Space: **Files → Add file → Upload files**, upload all four files
   from this folder (`app.py`, `requirements.txt`, `Dockerfile`, `README.md`).
4. Wait for the build to finish (the Space log ends with "Running on
   http://0.0.0.0:7860"). Your Space URL is shown at the top, e.g.
   `https://username-arena-relay.hf.space`.

## Connect Arena Desktop

1. **Settings → Gateway → Hugging Face Spaces relay**.
2. Paste the Space URL into the `url` field.
3. The `secret` is generated automatically the first time you save (any long
   random string works — it is both the channel credential and the address
   suffix; never share it).
4. Save. The card in **Agent Integrations** shows the stable address; the
   agent gets it in the session block like any other transport.

Notes:

- The free Space sleeps only when nothing is connected; an active desktop
  socket (with its 25 s heartbeat) keeps it awake. After a Space restart the
  desktop reconnects on its own within ~30 s.
- Requests larger than 256 KB and calls slower than ~95 s are rejected by the
  relay — the gateway itself has the same limits.
- The relay never sees plaintext tool traffic contents beyond forwarding
  bytes; the gateway's own bearer pairing code still protects every call.
