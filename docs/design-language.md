# Design language

The visual system of the storefront, the operator panel and the emails. Its underlying decisions live in [ADR-0016](decisions/0016-brand-and-type.md), [ADR-0026](decisions/0026-storefront-composition.md) and [ADR-0023](decisions/0023-email-templates.md); Persian copy rules and the glossary live in [Persian voice](persian-voice.md). Tokens live in `static/css/input.css` and `static/css/storefront.css`.

Only two sections here are fixed locks: the quality floor under [Principles](#principles) and [Decided by the owner](#decided-by-the-owner). Palette, type scale, spacing and component details describe the current design: change tokens rather than one-off rules, and update descriptive visual tests in the same change.

- [Principles](#principles)
- [Colour](#colour)
- [Typography](#typography)
- [Space, shape and layout](#space-shape-and-layout)
- [Motion](#motion)
- [Numbers, currency and right-to-left text](#numbers-currency-and-right-to-left-text)
- [Components](#components)
- [Email](#email)
- [Decided by the owner](#decided-by-the-owner)

## Principles

- **Visible bookkeeping.** A buyer's primary doubt is paying and receiving nothing. Hairlines, aligned figures, exact amounts, stated support hours and plain terms answer that doubt like a business that keeps records, not a campaign landing page.
- **Colour belongs to the goods.** Brand colours sit in product marks; surrounding chrome stays neutral with one interactive accent. Categories tint their own banners, headings and each product page's header and section strips.
- **Amber means attention:** the customer's move (unpaid order, awaited details, refund destination) or time running out (deadlines and countdowns), and nothing else.
- **Motion serves the reader.** Movement explains state or answers an action, never shifts layout or delays content, and stops under `prefers-reduced-motion`.
- **No style is banned and none is required.** Choices are argued from this business and judged on the rendered site at phone and desktop widths, never defaulted to generic templates.
- **The quality floor holds for any look:** WCAG 2.2 AA; nothing cut, overlapping or scrolling sideways from 320px wide; Core Web Vitals and font budgets; every asset self-hosted so pages render during international cuts; no inline style or script; and Persian typography's absolute rules below.

## Colour

Storefront tokens (`storefront.css`): Ground `#FFFFFF`, Soft fill `#F5F6F8`, Line `#DFE3E9`, Ink `#20252E`, Secondary `#566170`, Accent cobalt `#2459D3` (hover `#1946B0`, pressed `#153D98`, tint `#EDF2FF`), Footer graphite `#181D26` (text `#C9D0DB`, lines `#38414F`).

Semantic tokens (`input.css`): Attention `#D97706` / `#92400E`, With us cyan `#0891B2` / `#155E75`, Success `#16A34A` / `#166534`, Danger `#DC2626` / `#991B1B`, Field edge `#8C8C8C` (3.4:1 on white for WCAG 1.4.11). Cobalt marks only pressable elements; badges use a soft tint, border and dark text paired with words and an icon.

### Category tones

Categories choose one of seven panel-assigned tones (`--category-graphite` `#1b2230`, `berry` `#851d3d`, `plum` `#4d3271`, `teal` `#134558`, `cobalt` `#1d3fa6`, `olive` `#3c4519`, `forest` `#0b503a`), independent of slug, icon and loop illustration. Each passes 4.5:1 both on white and with white text over a 26% white highlight.

### Status tones

Every order state across storefront, panel, email and bot takes one of five tones ranked in `apps/orders/status.py` (`test_status_tones.py` enforces 4.5:1 contrast across light and dark panel themes):

| Tone | Means | Site badge | Panel tokens | Icon |
|---|---|---|---|---|
| Attention | Customer's move or time running out | `.badge--time` | `--panel-attention-*` | `clock` |
| Problem | Delay to chase or cancelled order (red, ranked last) | `.badge--danger` | `--panel-problem-*` | `alert`; `close` on cancelled |
| With us | Shop is preparing or reviewing | `.badge--progress` | `--panel-progress-*` | `progress` |
| Done | Delivered or confirmed | `.badge--ok` | `--panel-done-*` | `check` |
| Closed | Ended with nothing pending | `.badge--neutral` | `--panel-closed-*` | `close` |

Pills are non-interactive noun phrases of at most four words («در انتظار پرداخت», «تحویل‌شده»); adjacent headings state the fact or next action without repeating the pill. Site and panel flash notices share the four active tints (`ok`/check, `progress`/info-i, `time`/diamond, `danger`/triangle), exposing warning/error words visibly and success/info words once to screen readers. In the panel (`admin-experience.css`), remaining time and operator actions carry the visual weight.

## Typography

Estedad (`size-adjust: 82%`) sets headings and price figures; Vazirmatn sets body and controls (`Estedad Fallback` adjusts local Tahoma to `76.5%` to prevent layout shift). Both are self-hosted and subset ([development](development.md#front-end-assets)).

| Role | Face & weight | Size / line height |
|---|---|---|
| Home hero heading | Estedad 800 | `clamp(40px, 4.3vw, 62px)` / 1.35 (`40px` / 1.4 at `≤760px`, `34px` at `≤360px`) |
| `h1` · `h2` · `h3` · `h4` | Estedad 600 | `30px`/1.3 · `21px`/1.4 · `18px`/1.45 · `17px`/1.5 |
| Body prose | Vazirmatn 400 | `17px` / 1.85 (clears Persian descenders ج and ی) |
| Interface & buttons | Vazirmatn 400–500 | `15px` / 1.5–1.6 |
| Small / label / footnote | Vazirmatn 400–500 | `13px`/1.7 · `13px`/1.5 · `12px`/1.9 (12px hard floor) |
| Price figure & currency | Estedad 800 + Vazirmatn 400 | Contextual / 1.2; «تومان» at `0.72em` |

**Absolute Persian rules:** `letter-spacing: 0` everywhere except the six-digit code input (tracking breaks cursive joins); no italics (`font-synthesis: none`); no `text-transform` (preserves mixed brand names); no `text-align: justify`; weight steps of at least 200.

## Space, shape and layout

- **Spacing scale:** `4 · 8 · 12 · 16 · 24 · 32 · 48 · 64 · 96` px, keeping gaps between groups at least twice the gaps within them. Optical button padding (`11px 20px 9px`) and deeper block-end card padding accommodate low-sitting Persian ink and descenders.
- **Measure, radii, targets, bidi:** Prose blocks cap at `32rem`; controls use `--radius-sm` (`6px`), goods surfaces `--radius-lg` (`14px`), full-bleed bands `0`; interactive targets are at least `44px` tall; stylesheets use CSS logical properties only (`margin-inline-start`), mirroring directional chevrons while keeping clocks, locks, phones and cards upright.

## Motion

- **Timings:** `--dur-xs` `90ms` (press), `--dur` `140ms` (colour/state), `--dur-lg` `220ms` (reveal) with `--ease-out` and never `transition: all`.
- **Home service orbit** (`static/js/orbit.js`): the first twelve services of the shelf, departments taking turns, round a centre card naming the lit one: department, name, card price, delivery and a link. From `1200px` they turn as one constellation, eight on an outer ring and four on an inner one, one turn every 150 seconds, with a beam sweeping to the lit logo; the lit service changes every 3.4 seconds and its colour tints the stage. Pointing at or focusing a logo or the centre card lights it and holds the turn; pointing at a department pill lights its services. Each logo is a real `<a href>`, so a click or tap opens the product. No pause button (the owner's accepted trade against WCAG 2.2.2); it stops off screen, in a hidden tab and under `prefers-reduced-motion`. From `761px` to `1199px`, and without the script, it stands still as a centre row above a grid of the twelve logos; below `761px` it is hidden. The script is a blocking file, not deferred, so the head's `rel=expect` holds the first paint until the logos are placed.
- **Home rails** (`static/js/rails.js`): Advance one card every `4.5s` (staggered, rewinding at the end), holding on pointer, touch, keyboard focus, off-screen scroll or hidden tabs, waiting `9s` after manual scroll, and standing still when all cards fit or under `prefers-reduced-motion`.
- **Banner loops and cart toss:** Inline CSS-animated SVGs illustrate category and account banners; adding to cart tosses the product mark into the bouncing header cart before showing the toast.

## Numbers, currency and right-to-left text

- **Digits and figures:** Persian digits with ASCII thousands commas in all output (U+066C renders faintly); `direction: ltr` and Latin digits inside numeric inputs (accepting and normalising typed Persian digits). Tabular figures align codes and clocks, never the panel's Persian figures; Estedad prices stay proportional.
- **Money, promotions, `<bdi>` and dates:** Whole «تومان» everywhere (zero renders as «رایگان»; rial never appears). Timed promotions strike the original price in neutral grey and show a live amber countdown (`تا پایان تخفیف ۶ روز و ۰۵:۰۸:۴۴`, computed from server-sent remaining seconds); open-ended discounts show no clock. Dynamic Latin strings (`Product.name`, plans, specs, emails) wrap in `<bdi>` (or U+2068/U+2069 in Python strings). Dates render in Jalali with Tehran timestamps on history and security notices.

## Components

- **Ledger lines (`.fact`):** Label and value joined by a dotted leader lifted `-0.28em` to clear descenders; totals always show subtotal, discount and total as three lines.
- **Product cards:** Brand-tinted artwork panel (`2:1` desktop, `16:9` phone) with the service mark on a white tile and «PremShop» in the corner; title, delivery, neutral offer label, amber countdown, starting price and «گزینه‌های خرید» dialog sit outside the art.
- **Home, campaign banner and navigation:** Hero shows department pills, «اشتراک دلاری، پرداخت تومانی», deepest live discount, site-wide promise (`apps/catalog/promises.py`), support hours and the service orbit; scheduled campaigns sit below the hero with responsive WebP art and live high-contrast copy; department rails, a missing-service request card and FAQ cards follow. Desktop header uses quiet department tabs and a two-pane «همه‌ی محصولات» drawer; phone header collapses to one short row on upward scroll.
- **Product, cart and order pages:** Phone product pages order title, buy box, then benefits, specs, published buyer reviews and questions, ending with a whole-shop shuffle under «محصولات دیگر». Cart lines hold no stock reservation, keep unavailable plans visible with removal blocking checkout, and update in place. Customer orders group into the bot's four buckets («در انتظار پرداخت», «در جریان», «تحویل‌شده», «لغوشده») and share one hairline row layout across cart, checkout and order detail, with a focus-aware mobile sticky bar from three items up.
- **Empty states, focus, sign-out and icons:** Empty states take responsibility («پیدا نکردیم») and list the catalogue on missed search; every control has a continuous `:focus-visible` ring; sign-out confirms via dialog (falling back to direct POST without JS); site icons are shared SVGs.

## Email

Templates in `templates/email/` use table layout, inline styles, a warm-stone palette (`#FAFAF9`, `#1C1917`, `#E7E5E4`, cobalt `#2459D3` actions, amber `#D97706` expiry/attention), system Persian font stacks without web fonts, and `PremShop` set in Latin type so blocked images never break trust.

## Decided by the owner

Each item below changes only with the owner's explicit agreement:

- **«PremShop» on every product card**, omitted only on small cart, checkout and search tiles.
- **Discount clocks tick hours, minutes and seconds** even when whole days remain.
- **The home orbit stays**, moving with no pause button and lighting a service on hover or focus; no solar system, dark window or tilted 3D.
- **Home rails auto-advance without a pause button**, holding on hover, touch or focus.
- **Phone hero ends at its buttons**, hiding the service orbit below `761px`.
- **Department banners on the home page**, each in its own category colour with an inline SVG loop.
- **Amber means attention** (customer's move or time running out) and **cancelled orders read red** with the cross icon.
- **Checkout identifier warning** stays verbatim («امکان تغییر … پس از ثبت سفارش وجود ندارد. پیش از ثبت نهایی از درستی … وارد شده اطمینان حاصل کنید.»), pinned in `apps/payments/tests/test_views.py`.
- **Emoji in the Telegram bot and the offers seal only:** every bot panel button carries a related emoji, and every order its product's own, picked from the name with a plain box for a name the list does not know, because a bot button holds text only (`apps/core/telegram_emoji.py`); the offers seal floats one per kind of thing the shop sells (`templates/storefront/offer-art.html`). Those are the two files the emoji check in `test_written_voice.py` allows; the site uses SVG icons.
- **Hero headline carries no full stop** beneath department pills, while desktop header tabs stay uncoloured.
- **«محصولات دیگر» shuffles the whole shop** rather than ranking within one category.
- **Sign-out asks for confirmation** before ending the session.
- **Published buyer reviews sit above product questions** and below specifications.
- **Phone numbers must start with an allocated Iranian mobile prefix**, enforced in `apps/accounts/validators.py` and `static/js/input-format.js`.
