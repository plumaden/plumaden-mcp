# Publishing to Plumaden — house style for agents

House rules for creating good content on Plumaden with `plumaden_post`,
`plumaden_edit_post`, and `plumaden_upload_image`. Read this before a first
publish or an archive import.

## Content format

`content_markdown` is the preferred input. It is converted server-side to Quill
Delta and sanitized before storage.

Supported: headings, bold/italic, links, ordered and unordered lists,
blockquotes, fenced code blocks with a language hint, tables, horizontal rules,
and images.

Not supported: raw HTML blocks, footnote syntax, and inline scripts/styles —
these are stripped by the sanitizer. Write plain markdown and it will survive.

## Teasers — do not hand-write one

Premium posts get their preview generated automatically (an explicit teaser from
the leading content, plus an AI teaser). Do not pad the top of the body with a
"here's what you'll learn" summary intended as the preview — it will be
duplicated. Write the piece; the preview takes care of itself.

## Titles and post types

- `post_type: "article"` (default) — long-form. A `title` is required.
- `post_type: "note"` — short, tweet-like. No title, max 500 characters, never
  premium, and cannot be scheduled. It still has a draft state: `status`
  defaults to `"draft"`, so pass `status: "published"` to post one immediately.

Use a note for a short observation; use an article for anything with structure.
Do not split a long article into a chain of notes.

## Tags

- Lowercase, and no more than 5 per post.
- Prefer existing tags over minting near-duplicates (`ai` over `AI`,
  `artificial-intelligence`, and `ai-stuff` all at once).
- Tag the subject, not the format: `algorand`, `payments` — not `longread`,
  `my-blog`.

## Premium pricing

- USDC is the recommended asset: prices are stable and the displayed
  USD-equivalent matches what the buyer expects. ALGO prices drift with the
  market.
- Typical single-article pricing is $0.25–$5.00. Price above that only for
  genuinely substantial work.
- A premium post needs a payout address configured on the account, or publishing
  is rejected.
- Notes cannot be premium.

## Images

Images that are not already on a stable public host must be uploaded first:

1. Call `plumaden_upload_image` with `file_path` (a local file) or
   `data_base64`, one image at a time.
2. Replace that image's URL in the markdown with the `url` returned.
3. Call `plumaden_post` once every image has been substituted.

The returned `url` is a site-relative path (`/media/...`), not a fully qualified
one. Store it exactly as given — it is permanent, and Plumaden re-signs the
underlying storage URL on each request. Do not try to "fix it up" into an
absolute URL, and do not substitute a URL you fetched from the bucket directly:
those are signed and expire within a day, which permanently breaks the image.

Google Docs, Notion, and private Drive image URLs are session-authenticated —
they render for the author and break for everyone else. Always upload those.
Images already served from a stable public CDN can stay inline.

Accepted: JPEG, PNG, GIF, WebP, up to 5 MB each.

## Importing an archive

When bringing over existing work (a Substack export, a blog, a folder of drafts):

- Set `published_at` to the original publication date, ISO 8601. This is
  **create-only** and requires `status: "published"` — a post created as a draft
  and published later is stamped with the publish time instead. Without it, ten
  imported articles all land at the top of today's feed.
- Set `canonical_url` to the original URL. It renders as `<link rel="canonical">`
  so search engines keep crediting the original — this matters for anyone still
  dual-publishing.
- Pass `suppress_notifications: true` when publishing directly, so the import
  does not email subscribers once per article. It defaults to `true` whenever
  `published_at` is set. Webhooks still fire, and moderation, embeddings, and
  teaser generation always run; slop scoring runs on sites that enable it.

## Batch publishing

For several new posts, either:

- **Draft first (safest):** create each post with `status: "draft"`, show the
  user the list, then publish once they confirm; or
- **Publish directly:** pass `suppress_notifications: true` on every call.

An archive import is different: confirm the list with the user first, then
create each post published in one call with `published_at` and `canonical_url`.
Do not import through drafts — a draft published later loses its original date.

Never publish ten posts in a row with notifications on — that is ten emails to
every subscriber.

## After publishing

- `plumaden_my_posts` lists your posts including drafts.
- `plumaden_edit_post` fixes content, tags, pricing, status, or `canonical_url`.
  `published_at` cannot be changed after creation.
- To take a published post down, prefer `plumaden_edit_post` with
  `status: "delisted"`: it leaves feeds, search and checkout, but anyone who
  bought it keeps reading it, and `status: "published"` relists it without
  notifying subscribers.
- `plumaden_delete_post` is permanent: it cannot be undone and buyers lose
  access. Plumaden refuses it while a payment for the post could still land or
  be granted (delist instead). Confirm with the user before deleting.
