# Adeel Raja News Hub — Facebook Newsroom

News Hub is the continuous Facebook publishing operation for Adeel Raja's media desk.

## Publishing streams
- **News posters:** verified, editorially selected Pakistan and international stories, published as branded Facebook Page photo posts.
- **YouTube promotions:** new videos from the configured Adeel Raja channel feeds, published as native Facebook link posts. These remain part of the Facebook content mix.
- **Breaking news:** high-urgency items use the existing priority lane, subject to configured safeguards and publication spacing.

## Editorial safeguards
- Urdu/English output; no Devanagari.
- Existing blocked-source and publisher-provenance rules remain in force.
- P1–P3 may be publishable; P4 is held for review; P5 duplicates/stale items are excluded.
- Google Trends/search are discovery signals, not verification or editorial ranking authority.
- Existing queue persistence, pre-publish claim and Facebook confirmation checks are retained.

## Visual production
- The canonical newsroom poster renderer is `poster.py`.
- News posts render from the fixed local newsroom master before Facebook upload.
- Safe workflow-dispatch dry runs generate preview JPGs from the current approved news queue; YouTube/social-link records are not rendered as news posters.
- The workflow uploads the report and generated preview images as a GitHub Actions artifact.

## Scheduling
- GitHub Actions is configured to poll every ten minutes. GitHub-hosted cron is best-effort and may be delayed; a successful schedule configuration is not a guarantee of an exact ten-minute execution interval.
- Use workflow dispatch with publishing disabled for a safe preview. Enable publishing only for a deliberate production run.

## Required GitHub secrets
- `GEMINI_API_KEY` and/or configured secondary model credentials for editorial copy/analysis.
- `FB_PAGE_ID`
- `FB_PAGE_TOKEN` with the required Facebook Page publishing permissions.
- `GITHUB_TOKEN` is provided by Actions for queue/state persistence.

## Important operational note
A successful workflow run does not prove that a Facebook post was published. Confirm the report's publication result and Facebook post ID. Preview artifacts are diagnostic output, not published content.
