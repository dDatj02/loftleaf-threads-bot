# Loftleaf — Automated Threads Poster

Automated promotional posting system for the 3D cozy web game **Loftleaf — Đảo Mây Thư Thái** (`https://loftleaf.pages.dev`).

It runs on GitHub Actions **4 times daily**, picks a fresh content angle and matching artwork without repeating recent topics, generates natural Vietnamese cozy-gamer copy via the **Gemini API (`google-genai`)**, publishes image posts (plus automatic first-comment link replies when configured) via the **Threads Graph API**, and persists history in `post_history.json`.

---

## Project Structure

```text
.
├── .github/
│   └── workflows/
│       └── daily_threads_post.yml   # GitHub Actions scheduler (4x daily + manual trigger)
├── media/
│   ├── images/                      # 8 real gameplay JPEG screenshots + Day/Night comparison card
│   └── videos/                      # 4 short H.264/AAC gameplay MP4 clips (9s–19s)
├── game_profile.json                # Core game info, 15 content angles, 28 media items (images + videos)
├── post_history.json                # Published post history (auto-committed by GitHub Actions)
├── threads_poster.py                # Main Python automation script
├── requirements.txt                 # Python dependencies (google-genai, requests, python-dotenv)
├── .env.example                     # Sample environment file for local testing
└── README.md
```

---

## Posting Schedule (Vietnam Time / ICT, UTC+7)

Configured in `.github/workflows/daily_threads_post.yml`:

| Vietnam Time (ICT) | UTC Cron | Description |
| :--- | :--- | :--- |
| **01:00 AM** | `0 18 * * *` | Late-night chill / night-owl slot |
| **09:00 AM** | `0 2 * * *` | Morning coffee / Pomodoro kickoff |
| **04:00 PM (16:00)** | `0 9 * * *` | Afternoon break |
| **08:00 PM (20:00)** | `0 13 * * *` | Prime evening cozy-gaming slot |

You can also trigger a run manually anytime from **Actions → Daily Threads Auto-Poster (Loftleaf) → Run workflow** (including a `dry_run` toggle and optional `angle_id` override).

---

## How It Works

1. **Anti-Duplication Selection**:
   - Reads `posting_rules.cooldown_days` (`14`) and `post_history.json`.
   - Randomly picks an `angle_id` that has **not** appeared in the last 14 days.
   - Because 4 posts/day cycles through all 15 angles roughly every 4 days, once all 15 angles have been used within the 14-day window, it automatically picks the angle with the **oldest posting timestamp**.
   - Selects a matching asset from `media_library` (`best_for_categories`), prioritizing unused or least-recently used media.
2. **URL Normalization**:
   - Reads `GAME_PUBLIC_URL` (falling back to `core_info.play_url` in `game_profile.json`).
   - Joins relative paths where `needs_public_domain: true` (e.g. `/loftleaf-og-icon.jpg`, `/assets/icons/items/pet_dog.webp`) cleanly into `https://...` without duplicate `//`.
3. **Gemini Copy Generation**:
   - Uses the modern `google-genai` SDK (`gemini-3.5-flash-lite` by default; overridable via `GEMINI_MODEL`).
   - Sends `core_info`, `posting_rules`, the chosen angle, the selected image description, and the **5 most recent posts** so Gemini avoids repeating opening hooks or phrasing.
   - Enforces natural Vietnamese Threads style, `<= 2` hashtags, and strictly **`<= 450` characters** (never exceeding Threads' 500-character limit and never slicing URLs in half).
4. **Threads Graph API Publishing & CTA Handling**:
   - Supports both **`IMAGE`** (`image_url`) and **`VIDEO`** (`video_url`) posts via the two-step container flow (`POST /{THREADS_USER_ID}/threads` → status poll → `POST /{THREADS_USER_ID}/threads_publish`).
   - Video containers automatically poll up to 120 seconds for transcoding completion and fall back to a JPEG/PNG image if Threads rejects the container.
   - **`cta_style: "direct_link"`**: Ensures `{play_url}` is embedded cleanly in the main post caption.
   - **`cta_style: "comment_link"`**: Keeps the main post link-free and automatically posts a first-comment reply (`reply_to_id = post_id`) using `first_comment_template` with `{play_url}` filled in.
   - Records `date`, `angle_id`, `category`, `media_id`, `post_id`, `caption`, and `cta_style` in `post_history.json`.

---

## Local Setup & Dry-Run Testing

### 1. Install Dependencies (Python 3.10+)

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Configure Local Environment (Optional for Dry-Run)

Copy `.env.example` to `.env` and fill in your credentials:

```bash
cp .env.example .env
```

### 3. Run Locally in `--dry-run` Mode

```bash
# Uses Gemini if GEMINI_API_KEY is set, otherwise previews using sample_post:
python threads_poster.py --dry-run

# Test a specific angle and image/video (e.g., Day/Night card or Night->Day video clip):
python threads_poster.py --dry-run --angle-id 13 --media-id media_24
python threads_poster.py --dry-run --angle-id 13 --media-id media_28
```

`--dry-run` prints the full planned API endpoints, JSON payloads, character counts, and history record without calling Threads or modifying `post_history.json`.

---

## Configuring GitHub Secrets & Domain

### 1. Add GitHub Repository Secrets

Go to your GitHub repository → **Settings → Secrets and variables → Actions → Secrets** and add:

| Secret Name | Required | Description |
| :--- | :---: | :--- |
| `GEMINI_API_KEY` | Yes | API key from [Google AI Studio](https://aistudio.google.com/apikey) |
| `THREADS_USER_ID` | Yes | Your numeric Threads user ID (from Meta Threads Graph API) |
| `THREADS_ACCESS_TOKEN` | Yes | Long-lived Threads OAuth access token with `threads_basic` and `threads_content_publish` permissions |
| `GAME_PUBLIC_URL` | Optional | Public game base URL (e.g., `https://loftleaf.pages.dev` or your custom domain). Overrides `core_info.play_url`. |
| `MEDIA_PUBLIC_BASE_URL` | Optional | Public base URL for `media/images/` and `media/videos/` (recommended: `https://cdn.jsdelivr.net/gh/<user>/<repo>@main` so `.mp4` serves with `video/mp4` Content-Type). Defaults to `GAME_PUBLIC_URL` if hosted on Cloudflare Pages. |

*(Optional)* Under **Settings → Secrets and variables → Actions → Variables**, you can add `GEMINI_MODEL` (defaults to `gemini-3.5-flash-lite`).

### 2. Enable Workflow Write Permissions

The workflow commits updated `post_history.json` entries back to your default branch. `daily_threads_post.yml` already declares `permissions: contents: write`, and you should verify under **Settings → Actions → General → Workflow permissions** that Actions are allowed to read and write repository contents.

### 3. Replacing `YOUR_DOMAIN_HERE.com` & Public Image URLs

- `game_profile.json` is pre-configured with `"play_url": "https://loftleaf.pages.dev"`.
- If you previously had `"https://YOUR_DOMAIN_HERE.com"` or later move Loftleaf to a custom domain (e.g. `https://loftleaf.vn`):
  1. Either set the **`GAME_PUBLIC_URL`** GitHub Secret / environment variable to `https://loftleaf.vn`, **or** update `core_info.play_url` directly in `game_profile.json`.
  2. Never leave `YOUR_DOMAIN_HERE` in production — `threads_poster.py` will block live posting if the placeholder is still present.
- **Public Image Accessibility**:
  - Every `media_library` entry with `"needs_public_domain": true` (such as `/loftleaf-og-icon.jpg` or `/assets/icons/items/pet_dog.webp`) must be publicly accessible via HTTPS (`200 OK`, no auth/bot-challenge wall) at `{GAME_PUBLIC_URL}{url}` so Meta's servers can fetch it.
  - **Note on `.webp` images**: Meta's Threads Graph API officially lists **JPEG and PNG** as supported image formats. `media_04`–`media_16` currently reference `.webp` icons. `threads_poster.py` logs a warning for `.webp` URLs and includes an **automatic fallback** to a JPEG/PNG asset from `media_library` (`media_01`–`media_03`) if Threads rejects a `.webp` container. For maximum visual variety, consider also hosting `.png` or `.jpg` versions of `media_04`–`media_16` on Cloudflare Pages and updating their paths in `game_profile.json`.

### 4. Threads Access Token Renewal Reminder

Long-lived Threads access tokens expire after **60 days**. Set a calendar reminder (or a separate token-refresh workflow hitting `https://graph.threads.net/refresh_access_token`) to rotate `THREADS_ACCESS_TOKEN` before it expires.
