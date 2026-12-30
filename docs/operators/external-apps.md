# Connecting external apps (OpenChatCut and Open WebUI)

Vonk Forge serves OpenAI-compatible chat, speech, image, and video endpoints
from your private Controller so existing editors and chat clients can use your
Sparks as a local provider.

## Prerequisites and client keys

1. **Base address:** `https://<controller-host>` (or `https://<controller-host>/v1`
   when a client expects the `/v1` prefix).
2. **One client key per app with `--jobs`:** create a dedicated key for each app
   so its media jobs stay isolated to that app and existing chat-only keys do
   not gain job rights:

   ```bash
   vonkctl key create openchatcut --jobs
   vonkctl key create openwebui --jobs
   ```

   Store each key in a `0600` local file or the app's secret store; never commit
   keys to Git or shell history.
3. **Job behavior:**
   - Each `--jobs` key can queue up to 4 active/waiting jobs at once and can
     only inspect or download its own jobs.
   - Video jobs return an unauthenticated 1-hour signed download URL in
     `video_url` and `unsigned_urls` so editors can fetch finished clips without
     sending an `Authorization` header.
   - Job outputs expire after 24 hours; apps should download or import finished
     files promptly.
   - Image requests accept OpenAI's `quality` parameter and report `"auto"`.
4. **Two-Spark capacity:** keep a single-Spark chat model (for example
   `vonk-forge/qwen4-35b-a3b-nvfp4-dflash2-myllmbox-vllm-single` as `coder`)
   running on one Spark while swapping the second Spark between image, video,
   and speech recipes as needed.

## Recipes and measured waiting times

Measured on a single DGX Spark (alongside `coder` on the second Spark):

| Role | Recommended recipe | Suggested alias | Measured time | Notes |
| --- | --- | --- | --- | --- |
| Chat | `vonk-forge/qwen4-35b-a3b-nvfp4-dflash2-myllmbox-vllm-single` | `coder` | ~1–2 s | Keeps chat/assistant working during 1-Spark media jobs |
| Image | `vonk-forge/qwen-image-2-1-turbo-diffusers-single` | `gpt-image-2` | ~3.5–4.2 min (`1024x1024`–`1536x1024`) | Supports `size` and `seed`; fits inside Node `undici`'s 5-minute `headersTimeout` |
| Video (text-to-video) | `vonk-forge/fasth3-8step-v2-drowzeys-tensorfold-single` | `h3-video` | ~2.1–2.6 min (`864x480`, 5 s) | Fast 5 s clips; text-to-video only (`input_reference` returns `422`) |
| Video (first-frame / seed) | `vonk-forge/minimax-h3-fl2va-diffusers-single` | `h3-video` | ~8–10 min (`640x384`, 5 s) | Supports `first_frame` (`input_reference`), `last_frame`, `size`, `seconds` (`5..15`), and `seed` |
| Speech (TTS) | `vonk-forge/drama-3-exlr8-kindlingai-tessera-single` | `tts-1` | ~4–6 s | Returns `wav` or `pcm` (`voice: "default"`) |

> **Why `qwen-image-2-1-turbo-diffusers-single` for images?** Slower image
> recipes such as `minimax-h3-image-sglang-single` (~7.5 min) exceed Node's
> built-in 5-minute `undici` `headersTimeout` in OpenChatCut. Use
> `qwen-image-2-1-turbo-diffusers-single` for interactive app requests.

---

## OpenChatCut

OpenChatCut uses Vonk Forge for its chat assistant, image generation, video
generation (via its `ofox` OpenAI-compatible video provider), and voiceover
synthesis, then edits and exports locally.

### Configuration

Place the following in OpenChatCut's `.env.local` (mode `0600`) or enter the
same values in its Settings UI (`POST /api/keys`):

```dotenv
LLM_PROVIDER=openai
LLM_OPENAI_BASE_URL=https://<controller-host>/v1
LLM_OPENAI_API_KEY=<openchatcut-key>
LLM_OPENAI_MODEL=coder
LLM_OPENAI_API_MODE=chat

IMAGE_BASE_URL=https://<controller-host>
IMAGE_API_KEY=<openchatcut-key>

LLM_OFOX_BASE_URL=https://<controller-host>/v1
LLM_OFOX_API_KEY=<openchatcut-key>
OFOX_VIDEO_MODEL=h3-video

OPENAI_API_KEY=<openchatcut-key>
OPENAI_TTS_MODEL=tts-1
PREFERRED_VOICE_VENDOR=openai
```

### Model names and requests

- **Chat:** `coder` (`POST /v1/chat/completions`)
- **Images:** `gpt-image-2` (`POST /v1/images/generations`) — run
  `qwen-image-2-1-turbo-diffusers-single` as `gpt-image-2`.
- **Video:** select the `ofox` video provider (`OFOX_VIDEO_MODEL=h3-video`).
  - For fast text-to-video (`5 s`, `16:9`, `480p`), run
    `fasth3-8step-v2-drowzeys-tensorfold-single` as `h3-video`.
  - For first-frame / last-frame clips or custom `seed`, run
    `minimax-h3-fl2va-diffusers-single` as `h3-video` (keep clip duration to
    `5 s` so jobs finish inside OpenChatCut's 15-minute video timeout).
- **Voiceover:** select the `openai` voice provider with `modelId: "tts-1"`,
  `voiceId: "default"`, and `outputFormat: "wav"` when running
  `drama-3-exlr8-kindlingai-tessera-single` as `tts-1` (OpenChatCut reuses
  `IMAGE_BASE_URL` as the OpenAI TTS base URL). To use a cloned voice, upload a
  WAV sample with `POST /v1/audio/voices` using the same client key (a standard
  inference key works; `--jobs` is not required), then set `voiceId` to the
  returned voice id; the Controller persists it under that key and injects it as
  an inline voice reference when `POST /v1/audio/speech` is forwarded through
  the gateway, so no state is provisioned on a Spark. Each key lists, uses and
  deletes only its own voices, and a cloned voice named like a built-in voice
  does not shadow the built-in voice for other keys.

---

## Open WebUI

Open WebUI natively supports OpenAI-compatible chat, images, video jobs
(`POST /v1/videos`, `GET /v1/videos/{id}`, `GET /v1/videos/{id}/content`), and
speech synthesis.

### Configuration

1. **Container / environment settings** (store the key in a `0600` env file):

   ```dotenv
   OPENAI_API_BASE_URL=https://<controller-host>/v1
   OPENAI_API_KEY=<openwebui-key>

   ENABLE_IMAGE_GENERATION=true
   IMAGE_GENERATION_ENGINE=openai
   IMAGES_OPENAI_API_BASE_URL=https://<controller-host>/v1
   IMAGES_OPENAI_API_KEY=<openwebui-key>
   IMAGE_GENERATION_MODEL=gpt-image-2
   IMAGE_SIZE=1024x1024

   AUDIO_TTS_ENGINE=openai
   AUDIO_TTS_OPENAI_API_BASE_URL=https://<controller-host>/v1
   AUDIO_TTS_OPENAI_API_KEY=<openwebui-key>
   AUDIO_TTS_MODEL=tts-1
   AUDIO_TTS_VOICE=default
   ```

2. **Video connection (Admin Settings → Videos):**
   - Enable **Video Generation**.
   - Add an `openai` connection with URL `https://<controller-host>/v1` and your
     `<openwebui-key>`.
   - Set default model to `h3-video`, default seconds `5`, and size `864x480`
     (for `FastH3`) or `640x384` (for `MiniMax H3 FL2VA`).

### Recipes to run

- **Chat + Images:** run `coder` on one Spark and
  `qwen-image-2-1-turbo-diffusers-single` as `gpt-image-2` on the other.
- **Chat + Video from a first frame:** run `coder` on one Spark and
  `minimax-h3-fl2va-diffusers-single` as `h3-video` on the other. Open WebUI's
  default `VIDEO_GENERATION_TIMEOUT` is 900 seconds (15 minutes).
- **Chat + Speech:** run `coder` on one Spark and
  `drama-3-exlr8-kindlingai-tessera-single` as `tts-1` on the other. Send
  `response_format: "wav"`; Open WebUI automatically transcodes WAV output to
  MP3 for browser playback.

---

## Troubleshooting and clear errors

- **Recipe not running or unknown alias:** on `/v1/videos` and
  `/v1/images/*`, requests to a previously loaded alias whose recipe is not
  currently running return `409` (`recipe <slug> (<alias>) is not running`),
  and requests to an unknown alias return `404` (`unknown model '<alias>'`),
  rather than hanging. Load the matching recipe in your active profile and
  check `GET /v1/models` with the app's key.
- **Unsupported parameter or input:** the gateway fails closed with `422` and
  explains the exact mismatch (for example, sending `input_reference` to
  text-only `fasth3-8step-v2-drowzeys-tensorfold-single`, or requesting a
  duration outside `5..15 s` on `minimax-h3-fl2va-diffusers-single`).
- **Missing `--jobs` permission:** a chat-only key is rejected on `/v1/videos`
  and job-backed `/v1/images/generations`; create a dedicated `--jobs` key for
  the app.
