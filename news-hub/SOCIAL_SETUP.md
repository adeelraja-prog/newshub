# Adeel Raja social-profile link promotions

News Hub checks the public posts/videos published by the owner's own accounts and creates
native Facebook Page link posts. It does not download or re-upload other platforms' media.

## Poll schedule

| Source | Check interval | Facebook distribution |
|---|---:|---|
| X (@adeelraja) | 2 hours | Link post, with source attribution (official API required) |
| YouTube (@adeelrajaviews, @adeelrajashorts and @pakistaninsideadeelraja) | 8 hours | Link post; queued Facebook promotions are spaced 4 hours apart |

Only YouTube and X are monitored. Instagram and TikTok are out of scope. All promotions share the Facebook Page queue; YouTube link promotions are separated by four hours. News posters remain separate.

The Facebook Page itself is intentionally not polled as a source: it is the destination,
and polling/reposting it would create a duplicate loop.

## YouTube channels

The YouTube monitor checks all three channels above. It resolves channel IDs from public @handles when needed and reads each channel's public RSS feed. The first scan queues uploads published today (Pakistan time), not older catalogue videos. Later scans queue only newly detected uploads. The public channel RSS feed returns only the latest 15 entries, so this is not a complete historical archive.

## GitHub Actions configuration

Open repository Settings -> Secrets and variables -> Actions.

Add these **repository secrets** (never paste tokens into source code or chat):

- `X_BEARER_TOKEN`: X API bearer token with read access to the account's posts.
- `IG_ACCESS_TOKEN`: Meta Graph API user/page access token authorized to read the connected Instagram professional account.
- `TIKTOK_ACCESS_TOKEN`: TikTok Display API user access token with `video.list` scope.

Add these **repository variables**:

- `X_USERNAME`: `adeelraja`
- `X_USER_ID`: optional X numeric user ID; if omitted, the API username lookup is used.
- `IG_USER_ID`: Instagram Graph API user ID for the connected professional account.

Existing Facebook publishing still requires `FB_PAGE_ID` and `FB_PAGE_TOKEN`.

### Platform requirements

- **X:** an X developer app and API access that permits reading the user's posts. X API access/limits depend on the developer plan.
- **Instagram:** the account must be Business or Creator and connected to the Facebook Page. The Meta app/token must have the required Instagram Graph API permissions to read its media.
- **TikTok:** a TikTok developer app approved for the Display API and the `video.list` scope. The access token must remain valid; renew it through the app's OAuth flow when it expires.

## First run and duplicate safety

For X, the first successful official API read seeds recent post IDs; later runs enqueue only IDs not previously seen. API failures do not advance the last-checked timestamp. X's terms prohibit automated scraping without express written permission; therefore the current X monitor uses its official API and cannot be changed to a scraper just to avoid credentials. YouTube uses public RSS and does not need an API key. Promotions are link posts with original URLs.

## Current limitation

GitHub Actions scheduled runs can be delayed by GitHub's scheduler. A ten-minute cron is a
requested cadence, not a guarantee that every run starts exactly on time. Current production
history shows runs closer to hourly; reliable two/eight-hour social polling is therefore best
effort until the runner cadence is moved to a dedicated always-on scheduler.
