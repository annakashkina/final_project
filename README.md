# codeprobe

Active learning tool for codebases. Engineers learn by reading real code and being quizzed on it, instead of reading the docs.

An AI tutor guides the learner through code snippets, asks questions, and verifies understanding before moving on. Based on research showing that scaffolded AI (+127% practice gains, no exam loss) and retrieval practice (g=0.50) outperform passive reading and plain chatbots.

**Tech stack:** Python 3 HTTP server with the `cryptography` package for storage encryption, vanilla JS frontend (no build step), JSONL storage (no database), any OpenAI-compatible LLM provider, optional ML line-reference validator (LightGBM). Live at [codeprobe-app.dev](https://codeprobe-app.dev).

## Setup

```bash
# 1. Install the server dependency in a local environment
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt

# 2. Configure your LLM provider (any OpenAI-compatible API)
cp .env.example .env
# Edit .env with your API key and endpoint

# 3. Start
python3 serve.py
# → http://localhost:3000
```

### Environment variables

| Variable | Description | Example |
|---|---|---|
| `LLM_API_KEY` | API key (omit for keyless local models) | `sk-...` |
| `LLM_API_URL` | Chat completions endpoint | `https://api.groq.com/openai/v1/chat/completions` |
| `LLM_MODEL` | Model identifier | `llama-3.3-70b-versatile` |
| `DASHBOARD_SECRET` | Optional random dashboard credential | Generated on startup if omitted |
| `FEEDBACK_PUBLIC_KEY` | Optional owner public key, see [feedback setup](#owner-feedback) | Base64 DER SPKI |

Works with Groq, xAI, OpenAI, Ollama, or any provider with an OpenAI-compatible `/v1/chat/completions` endpoint.

## Running tests

```bash
python -m pip install pytest
python -m pytest tests/ -v              # use Node 24 for the JavaScript checks
python tests/test_frontend_runner.py    # frontend unit tests only

# Optional browser integration test, also run in GitHub Actions
python -m pip install playwright
python -m playwright install --only-shell chromium
python -m tests.browser_smoke
```

Tests use temporary data, loopback HTTP and a stubbed tutor. The interoperability test opens Python-encrypted records in JavaScript and checks that tampering or moving a record between users or streams fails. The Chromium test covers key persistence across reloads, all four entry points, a readable export while paused and deletion failures.

## Repository structure

```
serve.py            Backend: HTTP server, API, auth, rate limiting, LLM proxy
records.py          Public-key encryption and conversion of legacy JSONL logs
progress.js         Browser key storage, registration, events and local export
tools/              Offline reader for owner feedback
validator.py        ML line-reference validator (LightGBM ranker, HMAC-signed model)
app.js              Frontend: lesson phases, chat, prompt construction
lessons.js          Main track index; lessons_*.js = other tracks (auto-discovered)
lessons/            Lesson content modules (C, C++, Python, Ruby, Rust, TypeScript, …)
dashboard.html/js   Admin dashboard with event counts and dates
privacy.html        Privacy policy
vendor/             Self-hosted highlight.js (BSD-3-Clause, see vendor/highlight.js/LICENSE)
tests/              Automated test suite
deploy/             Production deployment: deploy.sh, setup.sh, systemd unit
data/               Runtime user data (JSONL, gitignored)
```

## Production deployment

Automated via `deploy/deploy.sh` (rsync + `deploy/setup.sh` on the server): creates an unprivileged system user, installs Caddy with auto-HTTPS and security headers, generates secrets, signs the ML model, installs a hardened systemd unit (filesystem sandbox, 300 MB memory cap, auto-restart), and configures the firewall. Requirements: a Debian-based VPS with 512 MB RAM, a domain's A record, and your `.env`. Use `deploy/push.sh` for updates. Before upgrading, review the legacy data notes below and replace any old example dashboard secret. If a previous deployment copied a local `token` file, remove that copy and rotate the credential.

## ML line-reference validator

The tutor cites specific code lines and sometimes gets them wrong. `validator.py` post-processes every response: each cited line is re-scored against every line in the file by a trained ranker (33 features: identifier overlap, TF-IDF similarity, backtick-span matching), and wrong references are rewritten in milliseconds before the learner sees them. The model file is HMAC-SHA256 signed and verified before loading; without a key the platform simply runs with validation off. Training pipeline and evaluation live in the project's `ml/` directory.

## Writing lessons

Each file in `lessons/` exports a series object with a `name` and a `lessons` array:

```js
export const pythonLessons = { name: "Python", lessons: [
  {
    id: "auth-middleware",
    title: "How Auth Middleware Works",
    difficulty: "Intermediate",
    concepts: [
      "Request lifecycle",
      "Token validation",
      "Middleware chaining",
    ],
    code: `def auth_middleware(request):
      token = request.headers.get("Authorization")
      if not token or not verify(token):
          return Response(401)
      request.user = decode(token)
      return next(request)`,
    seedQuestions: [
      "What happens if the Authorization header is missing?",
      "Where does request.user come from downstream?",
    ],
  },
] };
```

Use `files` instead of `code` when a concept spans multiple files:

```js
{
  id: "api-route-flow",
  title: "Request Flow: Route to DB",
  files: [
    { name: "routes.py", code: `...` },
    { name: "models.py", code: `...` },
    { name: "db.py",     code: `...` },
  ],
  seedQuestions: [
    "Trace a GET /users request from route to database query",
  ],
}
```

### Generating lessons

The most efficient way to create new lessons is to point Claude Code, Codex or similar at your source and have it generate lesson objects using existing lessons as a template. Review and update as necessary.

Similarly, you can run Claude Code, Codex or similar periodically to check if the existing lessons are up-to-date with existing codebase, and update.

Each lesson gets its own id: to update the existing lesson without side-effects, update the lesson and keep the id. If you want the lesson to appear new - update the id as well.

### Lesson fields

| Field | Required | Description |
|---|---|---|
| `id` | yes | Unique identifier |
| `title` | yes | Short title |
| `difficulty` | yes | `Beginner`, `Intermediate`, `Advanced`, `Essential` |
| `concepts` | yes | Array of concept strings the lesson covers |
| `code` | * | Code string (single-file lessons) |
| `files` | * | Array of `{ name, code }` objects (multi-file lessons) |
| `seedQuestions` | yes | 2-3 questions shown before the session starts |
| `description` | no | One-line summary |
| `icon` | no | Emoji icon |
| `bridges` | no | `{ Language: "explanation..." }` for cross-language context |

\* Provide either `code` or `files`, not both.

## Encrypted progress

On a track page such as `/default`, select **save my progress**. Saving requires HTTPS or localhost, Web Crypto and IndexedDB. Lessons, daily quizzes, assessments and invites share one browser identity. The browser generates a 3072-bit RSA key pair and keeps its non-extractable private key in IndexedDB. The authenticated `POST /api/key` endpoint pins the first public key. It accepts repeat submissions of that key and refuses replacements.

The server encrypts each saved event and chat, including tutor retries, with a fresh AES-256-GCM key and 96-bit nonce. RSA-OAEP with SHA-256 wraps the AES key for that learner. Version 1 authenticates the learner ID and stream name as additional data. The server stores encrypted envelopes in `data/<uid>.enc.jsonl` and `data/<uid>_chat.enc.jsonl`. It refuses to save without a valid key. The registry contains the random ID, token hash, public key and timing metadata.

**Export before clearing site data.** Export downloads readable JSON after the browser decrypts the records from `GET /api/export`. Protect that file. Losing the browser profile, changing origin or clearing storage can permanently prevent decryption. The token can authorize deletion even if the key is gone. Pausing stops new server records. Local copies for resuming a session and reviewing quiz scores remain readable in the browser.

The server and configured AI provider still process live messages. This protects stored logs against disclosure. A compromised browser or a server serving malicious JavaScript could still access plaintext during use. See [privacy.html](privacy.html) for details.

### Upgrading existing installations

- Existing plaintext learner logs are converted when the original authenticated browser first submits its public key, including on export while paused. The server replaces each file only after writing its encrypted copy and keeps the old modification time. Logs for users who never return remain plaintext until deleted or expired by the 90-day inactivity cleanup. Protect any old backups separately.
- Stop the old server before upgrading. If a file is malformed or both old and new copies exist, migration stops and saving and export stay blocked for that learner. Preserve both files for review before retrying. The dashboard and export API never return legacy plaintext.
- The dashboard at `/dashboard/<DASHBOARD_SECRET>` shows pseudonymous identifiers, counts and dates. The old timeline endpoint returns HTTP 410. Use the learner's exported JSON with their permission for any analysis requiring content.

## Owner feedback

Feedback is a separate message for the site owner. Sending is disabled unless a valid owner public key is configured. Generate a dedicated passphrase-protected key **on the owner's computer, outside the repository and deployment directory**.

```bash
openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -aes-256-cbc -out "$HOME/codeprobe-feedback.pem"
openssl pkey -in "$HOME/codeprobe-feedback.pem" -pubout -outform DER | openssl base64 -A
```

Put only the single-line public output in `FEEDBACK_PUBLIC_KEY` in the server's `.env` and restart. Keep the PEM file and passphrase offline. On startup the configured server also converts an older `data/_feedback.jsonl` inbox. Without a key it leaves that file untouched and warns the operator.

Copy `data/_feedback.enc.jsonl` to the owner's computer securely. From the local checkout with dependencies installed, read it with the following command.

```bash
python tools/read_feedback.py "$HOME/codeprobe-feedback.pem" "$HOME/_feedback.enc.jsonl"
```

The reader prompts for the passphrase and prints one JSON object per line. Keep old keys and archive the corresponding inbox before changing keys. Feedback contains the message, lesson and submission time, without the learner ID. The owner manages its retention separately.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for the branching strategy, commit conventions, and code style.

## License

MIT — see [LICENSE](LICENSE). Bundled third-party code: highlight.js v11.9.0 (BSD-3-Clause, [vendor/highlight.js/LICENSE](vendor/highlight.js/LICENSE)).
