# Sponsor integration ideas (draft, Dec 5 2026)

## Can prize tokens be sold?
- AR (Arweave) and MX (MEXC) both trade on exchanges, MEXC included, so yes.
- Selling needs an exchange account with ID checks (KYC), and the price can move before you sell.
- The MEXC prize is only for "eligible and regulated jurisdictions". Check your country first.

## Arweave: deep fit (recommended)
Arweave becomes the farm's shared storage for its shots, not just a place to dump the final file.

1. **Permanent shot cache.** Each rendered segment is stored on Arweave under a key made from a hash of
   (workflow, prompt, seed, keyframes, guide clip). Before rendering a shot, the farm checks Arweave first.
   A shot that was already rendered is never paid for twice, by you or by anyone else.
2. **The film is a manifest.** The finished film is an Arweave path manifest (one record listing every shot,
   in order). Editing shot 4 means rendering only shot 4 and publishing a new manifest. Old versions keep working.
3. **Remix / fork.** Anyone can fork someone's film manifest, change one shot's prompt, and pay for one segment
   instead of the whole film. This is the new idea for the blog post.
4. **Data path for GPU nodes.** Nosana nodes download keyframes and guide clips from an Arweave gateway
   instead of having them uploaded to each node. The farm stops being the single source of the files.

Avoid calling this "verifiable receipts". That idea is already taken by another entry. Frame it as a render cache and asset pipeline.

Cost: uploads cost AR. Arweave advertises $2,500 in storage credits for participants. Claim those before spending any money.

Metric for the post: the cache hit rate and the cost saved when one shot of a film is edited, compared with a full re-render.

## MEXC: weak fit
MEXC is a crypto exchange, so there's little for a render farm to plug into.
- The only honest link is read-only: price the render cost live in NOS (Nosana's token) and AR, using MEXC's
  public market data. No account, keys or trading. This is shallow, and judges will see that.
- Anything deeper means trading or holding real funds (for example, auto-buying NOS to top up compute).
  That's real money, and "trading bots" are on the killed-ideas list.
- Recommendation: skip MEXC. Spend the time on Arweave.
