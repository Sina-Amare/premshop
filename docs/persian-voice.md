# Persian voice

PremShop’s voice across the shop, operator panel, email, Telegram and SMS. Visual rules: [design language](design-language.md).

Use short, natural Persian. Say what happened, what comes next, and what affects purchase, price, delivery or access. Let visible statuses speak for themselves. Keep it professional and reserve conversational Persian for the FAQ ([Register](#register)).

- [How to write a line](#how-to-write-a-line)
- [Lines the owner rewrote](#lines-the-owner-rewrote)
- [Building a line](#building-a-line)
- [Register](#register)
- [Rules for every register](#rules-for-every-register)
- [Glossary](#glossary)
- [Editorial review guide](#editorial-review-guide)

## How to write a line

The examples carry the judgment; the rules only name it. Take every new or changed line through six steps:

1. **Situation, in Persian.** Who sees the line, what they know, what happened and what they do next. Buyers do not know internal counters or buckets; operators know the shop, not its code.
2. **Whether it belongs.** Read it beside the heading, status pill, labels and buttons already on screen. Keep, rewrite, shorten or delete ([Editorial review guide](#editorial-review-guide)).
3. **Facts behind it.** Check the code branch's actual recipient, amount, limit, deadline and completed event.
4. **Words.** Match [Register](#register), [Building a line](#building-a-line), [Glossary](#glossary) and [Lines the owner rewrote](#lines-the-owner-rewrote).
5. **Rendered result.** Check 390 and 1440 widths across states, plain-text email beside HTML, and bot or SMS messages standalone.
6. **Second reader,** in rendered context.

Reuse the judgment, never stamp one sentence's shape onto unrelated copy.

### Written in Persian

Think and write in Persian from the situation, the way a Persian shopkeeper would say it to that reader. Never translate an English draft word by word: «درخواست کد ثبت شد» ("request submitted"), «بررسی کنید» ("check") and «در اختیار کسی نگذارید» ("do not share") are rewritten from scratch, not polished.

### How a translated line gives itself away

Checking a line against code proves it true, not natural. Put the draft away, say the thought aloud to the reader, write what you said, then re-check the code. `apps/core/tests/test_persian_register.py` catches pattern-level tells.

| Tell | Translated | Said in Persian | Why |
|---|---|---|---|
| System state over reader state | «از این شبکه پشت سر هم جستجو شده است.» | «فعلاً نمی‌توانید جستجو کنید.» / «یک دقیقه دیگر دوباره امتحان کنید.» | Say search paused and when to retry. |
| English heading shape | «چه چیزهایی می‌گیرید» | «امکانات» | One noun beats an English question. |
| Noun for verb | «این کد تخفیف به تعداد مجاز استفاده رسیده است.» | «ظرفیت این کد تخفیف تمام شده است.» / «از این کد تخفیف قبلاً استفاده کرده‌اید.» | Say it ran out. |
| Subjectless passive | «تعداد ایمیل‌های ارسالی خوانده نشد.» | «تعداد ایمیل‌های فرستاده‌شده در دسترس نیست، پس فعلاً فقط ایمیل‌های امنیتی را می‌فرستیم.» | Name the consequence; idioms like «ارسال کد ناموفق بود» stay. |
| Manual clause order | «اگر قبلاً با حساب کاربری‌تان محصولی به سبد خرید اضافه کرده‌اید، پس از ورود به حساب آن را همین‌جا می‌بینید.» | «قبلاً با حسابتان سرویسی به سبد اضافه کرده بودید؟ وارد شوید تا آن را اینجا ببینید.» | Ask first, then give the action. |
| Status as report | «پیش‌نمایش نشان می‌دهد تغییرات فرم چگونه دیده می‌شوند.» | «اینجا تغییرات را پیش از ذخیره می‌بینید.» | Say what shows. |
| Not until | «تا برنامه روشن نشود، قیمت‌ها عوض نمی‌شود.» | «برای به‌روز شدن قیمت‌ها، برنامه را روشن کنید.» | Two negatives. |
| Two words, one concept | «ظرفیت» then «سقف» for mail quota | «سهمیه» everywhere | One word per concept. |
| Stiff phrasing | «دیگر لازم نیست هر بار از اول بگویید» | «لازم نیست هر بار حرف‌هایتان را تکرار کنید» | Name the irritation. |
| Narrowing a feature | «ارائه‌تان را با صدا تمرین کنید» | «با هوش مصنوعی با صدای طبیعی و روان صحبت کنید و همان لحظه جواب بگیرید.» | Lead with the broad experience, not one niche scenario. |

## Lines the owner rewrote

Every line the owner rewrites joins this table beside what it replaced. `apps/core/tests/test_owner_lines.py` fails if an owner line leaves the shipped copy or a rejected line returns.

| Rejected | The owner's line | What changed |
|---|---|---|
| «برای دریافت کد در تلگرام، باید قبلاً آن را از صفحه‌ی حساب کاربری وصل کرده باشید.» | «برای دریافت کد در تلگرام باید از قبل آن را از صفحه‌ی حساب کاربری به حساب تلگرامتان متصل کرده باشید.» | Names both ends. |
| «درخواست کد ثبت شد. ربات پریمشاپ را در تلگرام بررسی کنید.» | «کد به ربات پرم‌شاپ در حساب تلگرام شما فرستاده شد.», with «ربات پرم‌شاپ» linking straight to the bot | Drops translated «ثبت شد» / «بررسی کنید» and fixes spelling; shipped as «اگر حساب تلگرامتان به حساب کاربری متصل باشد، کد ورود را در ربات پرم‌شاپ می‌بینید.» because the request is queued before delivery is known. |
| «این کد را در اختیار کسی نگذارید.» | «این کد را به کسی ندهید.» | Plain Persian warning. |
| «اطلاعات ورود اکانت یا کد تحویل‌شده کار نمی‌کند.» | «اطلاعات ورود اکانت یا کد تحویل‌داده‌شده درست نیست.» | «تحویل‌داده‌شده» and «درست نیست». |
| «نظر می‌تواند تا ۱۰۰۰ نویسه باشد.» | «تا ۱۰۰۰ کاراکتر می‌توانید بنویسید.» | Everyday «کاراکتر», buyer-addressed. |
| «۴ از ۵، بر اساس ۱ نظر» | «۴ از ۵ · ۱ نظر» | Drops filler preposition. |
| «خریدار تأییدشده» | «خریدار» | Purchase already gates reviews. |
| «نظرتان در انتظار بررسی است.» | «اگر نظرتان تأیید شود، در صفحه‌ی سرویس دیده می‌شود.» | States outcome, not queue state. |
| «با این حساب تلگرام در هر ۲۴ ساعت بیشتر از ۵ بار نمی‌توانید اتصال را تأیید کنید. پس از پایان این بازه دوباره امتحان کنید.» | «با این حساب تلگرام در هر ۲۴ ساعت بیشتر از ۵ بار نمی‌توانید اتصال را تأیید کنید.» | Window implies retry. |
| «برای ادامه‌ی اتصال، از صفحه‌ی حساب کاربری لینک جدیدی بگیرید.» | «از صفحه‌ی حساب کاربری لینک جدیدی بگیرید.» | Heading already states expiry. |
| «اگر درباره‌ی خرید یا سفارشتان سؤالی دارید، از دکمه‌ی «پشتیبانی» پیام بدهید تا پیام به دست ما برسد.» | «به پشتیبانی پیام بدهید.» | «پشتیبانی» is the link. |
| «می‌توانید جزئیات و اقدامات موردنیاز برای تحویل سفارش را در صفحه‌ی سفارش ببینید.» | «مراحل تحویل را در صفحه‌ی سفارش ببینید.» | Cuts heavy noun stack. |
| «رسید و خبرهای سفارش‌های بعدی به این نشانی می‌رسد. ایمیل سفارش‌هایی که قبلاً ثبت کرده‌اید، عوض نمی‌شود.» | «رسید و اطلاعات سفارش‌های بعدی به ایمیل شما ارسال می‌شود.» | Direct address purpose. |
| «ایمیل Gmail خود را وارد کنید. برای دیدن اطلاعات تحویل، کد را به همین ایمیل می‌فرستیم.» | «ایمیل Gmail خود را وارد کنید.» | Hint above already explains delivery. |
| «اگر از لینک یک محصول به این صفحه رسیده‌اید، نامش را جستجو کنید یا از فهرست محصولات به خرید ادامه دهید.» | «شاید آدرس اشتباه است، یا این سرویس را دیگر نمی‌فروشیم.» | Plain 404 cause. |
| «اگر می‌خواهید خرید بقیه‌ی محصولات را ادامه دهید، این مورد را از سبد خرید حذف کنید.» | «برای ادامه‌ی خرید، لطفاً این مورد را از سبد خرید خود حذف کنید.» | Direct action on marked item. |
| «برای خرید، محصولتان را از فهرست پیدا کنید و به سبد اضافه کنید.» | «برای شروع، یک سرویس را انتخاب کنید.» | One empty-cart step. |
| «با ساخت شناسه‌ی جدید، شناسه‌ی قبلی همان لحظه از اعتبار می‌افتد.» | «با ساخت شناسه‌ی جدید، شناسه‌ی قبلی باطل می‌شود.» | «باطل می‌شود». |
| «برای تحویل فعلاً کاری لازم نیست.» | «فعلاً نیازی نیست کاری انجام دهید.» | Stands alone under deadline heading. |
| «این سفارش ایمیل ندارد.» | «برای این سفارش ایمیلی ثبت نشده است.» | States what was recorded. |
| «اطلاعات فعال‌سازی لازم است» | «برای فعال‌سازی به اطلاعات شما نیاز داریم» | Active shop voice. |
| «روزی که توضیحات محصول را با منابع بررسی کردید.» | «تاریخ آخرین بررسی صحت اطلاعات محصول» | Noun-phrase field hint. |
| «از این گزینه تا ۳ مورد می‌توانید بخرید.» | «تا ۳ عدد می‌توانید بخرید.» | «عدد» without «گزینه» / «مورد» or «محصول». |
| «وضعیت تعطیلی تغییر کرد. صفحه را دوباره باز کنید.» | «تعطیلات تمام شد و برگشتیم.» | Natural reopening notice. |
| «نتوانستیم کد را به ایمیل سفارش بفرستیم. چند دقیقه دیگر دوباره کد بگیرید.» | «ارسال کد ناموفق بود. چند دقیقه دیگر دوباره امتحان کنید.» | Standard failure and retry; SMS says «ارسال پیامک ناموفق بود». |

## Building a line

Model sentence: «تأیید پرداخت، پشتیبانی، تحویل و گزارش هر سفارش را هم در تلگرام پیگیری کنید.»

- **Content first, then one verb.** Name the concrete items, then the single verb acting on them.
- **A second verb only for a second real action:** «رمز ایمیلتان را عوض کنید و به پشتیبانی خبر بدهید.» Avoid narrating chains of consequences.
- **One fluent sentence per message,** even with a condition, place and action; split only for a second distinct thought or chained «که» clauses, and keep labels as labels («پشتیبانی: @premshop_support»).

## Register

| Surface | Register |
|---|---|
| FAQ questions and answers | Polite conversational Persian: «می‌تونید», «رو», «می‌شه», «تومن» |
| Storefront, product prose, cart, checkout, account, orders, emails, bot, errors | Standard written Persian, natural and polite: «می‌توانید», «را», «می‌شود» |
| Buttons, navigation, field labels | Short neutral verbal nouns naming the outcome: «دریافت کد ورود», «ثبت سفارش», never «ـید» |
| Operator panel | Standard written Persian; labels are noun phrases |
| Legal and SEO prose | Standard written Persian without bureaucratic verbs |

## Rules for every register

- **Address and consistency:** «شما» through «ـید» without repeating «شما» in every sentence; never «تو», «واسه», «می‌تونین» or «می‌باشه». Never mix registers in one sentence («حسابتان» + «می‌توانید» ✓ · «حسابتون» + «می‌تونید» in FAQ ✓ · «حسابتان» + «می‌تونید» ✗).
- **No bureaucratic markers:** «می‌باشد», «می‌گردد», «صورت می‌گیرد», «جهت», «لذا», «نمایید», «مذکور», or passive «توسط».
- **Orthography and bidi:** Half-space in «می‌» and «ها»; ezafe «ـه‌ی» after silent ه («مشاهده‌ی همه»), never «ـهٔ»; clitics joined except after ه («شماره‌تان»); «تأیید», Persian «ی» and «ک». Never open a Persian line with a Latin word («سرویس Netflix …»), because Telegram and plain-text email set line direction from the first character.
- **Commitments and promises:** Every money or time commitment names the number, the starting event («پس از تأیید پرداخت», «پس از تحویل») and the shop as actor. Site-wide promises live in `apps/catalog/promises.py` and hold for every public product (`test_promises.py`).
- **Limits, numbers and names:** «تا ۳ عدد می‌توانید بخرید.», never «قابل» + infinitive; «تا ۱۲ ساعت», never «سریع» or superlatives («بهترین», «سریع‌ترین»). Product names stay in English except in search aliases and page titles. Currency is «تومان» («تومن» allowed only in conversational FAQ).
- **Formatting and market terms:** Operator text stands alone without template wrapping; punctuation uses «،», «؟» and «» with no em dash and at most one «؛» per page. FAQ answers target two sentences and 30 words without cutting money terms. Use market words («۲ کاربره», «پخش هم‌زمان: ۲ دستگاه», «نوع اکانت: اختصاصی / اشتراکی»), concrete product capabilities, and honest limitations («سرویس Netflix با آی‌پی ایران باز نمی‌شود.»).
- **Product pages sell:** Lead with what buyers get done in warm, natural Persian. Describe the broad experience («ایده‌هایتان را به واقعیت تبدیل کنید»). Under the name, use up to 90 characters and three 20-character tags. Open selling sections briefly, then one `###` per outcome and one feature per outcome. Put purchase-changing limits in «پیش از خرید». Skip defensive caveats and familiar facts about Iran. Use «بهتر» for quality, «بیشتر» for quantity.
- **Paid plans:** Lead with a verified paid benefit. When answering why to upgrade, start with a problem the buyer recognizes. «اگر سهمیه‌ی Codex هم وسط کدنویسی تمام شود، کارتان همان‌جا گیر می‌کند.» Then say how the paid plan helps. Keep Free brief and verify any time or quota.
- **One verb, two halves:** «تمام و … تبدیل کنید», not «تمام کنید و … تبدیل کنید»; fixed pairs stay («صبر کنید و دوباره امتحان کنید»).
- **No generated clichés:** Avoid «همچنین», «علاوه بر این», «لازم به ذکر است», «با خیال راحت», «نگران نباشید», «به راحتی», «تنها با چند کلیک», «تجربه‌ای بی‌نظیر», «ما در پرم‌شاپ», «در دنیای امروز», «نه تنها … بلکه», synonym pairs («امن و مطمئن») and three-adjective cadences.

## Glossary

| Concept | Write | Not |
|---|---|---|
| PremShop customer account | «حساب کاربری» («ورود به حساب», «خروج از حساب») | «حساب» for both shop and third-party services |
| Third-party service account | «اکانت» | «حساب», «ایمیل حساب OpenAI» |
| Customer's Telegram | «حساب تلگرام» («حساب تلگرامتان») | «اکانت تلگرام» |
| Delivered login credentials | «اطلاعات ورود اکانت» | «اطلاعات حساب» |
| Activation on buyer's account | «فعال‌سازی روی اکانت شخصی»; «روی اکانت خودتان فعال می‌شود» | «روی اکانت شخصی شما», «روی ایمیل شما» |
| Private ready-made account | «اکانت آماده‌ی اختصاصی» | «اختصاصی» for an upgrade on buyer's account |
| Shared ready-made account | «اکانت آماده‌ی اشتراکی»; «پروفایل اختصاصی» only when sold per profile | «یک پروفایل اختصاصی» beside «نوع اکانت: اختصاصی» |
| License and gift card codes | «کد لایسنس», «کد گیفت کارت» | «کد / لایسنس»; «گیفت کارت» as delivery type |
| Gift card | «گیفت کارت» | «کارت‌های هدیه», «گیفت‌کارت» |
| Option picked by buyer | Shop: «مدت اشتراک» / «مبلغ کارت»; browsing: «سرویس»; orders: «سفارش» / «خرید» / name; panel: «محصول» / «پلن» | «محصول», «پلن», «گزینه» to customers |
| Delivery window | Customer: «زمان تحویل»; operator: «مهلت تحویل» | «مهلت هر محصول» to customers |
| Warranty | «گارانتی» with length and start | «پشتیبانی: تا پایان دوره» |
| Refund | Customer: «بازگشت وجه» with condition; operator: «بازپرداخت» | «ضمانت بازگشت وجه», «پول برمی‌گرده» |
| Remaining | «مانده», «باقی‌مانده» | «مونده», «باقی‌مونده» |
| Ended discount / section | «تخفیف تمام شد» / «تخفیف‌ها» | «تخفیف تموم شد» / «تخفیف‌دارها» |
| Mobile number / member since | «شماره‌ی موبایل» / «تاریخ عضویت» | «شماره تماس», «شماره موبایل» / «عضو از» |
| Sign-in code | «کد ورود» | «کد تأیید» |
| Off-sale product | «ناموجود» (public page stays while valid, buying off) | «ناموجود» meaning hidden draft |
| Empty search / search label | «پیدا نکردیم» / «جستجو» | «پیدا نشد», «رو نداریم» |
| Support hours | «هر روز، ساعت ۱۰ تا ۲۲» | «هر روز ۱۰ تا ۲۲», «بین ساعت ۱۰ تا ۲۲» |
| Panel sections / row / new / add | «فروشگاه», «کاربران» / «مورد» / «جدید» / «افزودن» | «کاتالوگ», «مشتریان» / «رکورد» / «تازه» / «اضافه کردن», «ایجاد» |
| Panel: refresh, open, retry, past changes | «به‌روزرسانی», «مشاهده‌ی …», «تلاش دوباره», «تاریخچه» | «بروزرسانی», «دیدن …», «سوابق» |
| Panel: cost, price paid, loss, estimate | «قیمت تأمین», «قیمت فعلی», «ضرر», «برآورد» | «هزینه‌ی تأمین», «زیان», «تخمین» |
| Panel: supplier's product, tie to a plan | «پیشنهاد», «اتصال» | «لینک», «مپ» |
| Panel: watch, unfinished fields, mail allowance | «بررسی خودکار», «مورد ناقص», «سهمیه» | «پایش», «کمبود», «ظرفیت» |
| Ezafe after silent ه | «ـه‌ی» («مشاهده‌ی همه») | «مشاهده همه» |

Checks: `test_storefront_copy.py`, `test_persian_register.py`, `test_copy.py` and `test_owner_lines.py`.

## Editorial review guide

### When text earns its place

Read headings, badges, labels and buttons together; drop repeats: in `supply_delayed` the heading and deadline already say delivery moved; an empty cart's «دیدن سرویس‌ها» button covers browsing, while signing in to recover a cart earns a line.

Keep unshown consequences or irreversible rules: the refund form states the transfer happens outside the site and cannot be edited once saved; a disabled cart or checkout button keeps its reason.

### Surface needs

- **Home and search:** Reason to browse and path forward; on missed search, keep both the catalogue list and the Telegram invitation.
- **Product page:** Concrete tasks, aligned price and duration units, «مدت اشتراک» or «مبلغ کارت», and limitations.
- **Cart and checkout:** Only what changes the total, blocks checkout or starts a deadline.
- **Account and orders:** Which account, order or item is affected; on mixed orders, each item's state and next action.
- **Email, Telegram, SMS:** Subject, title, body and button read as one message — warm complete email, concise bot message, minimal SMS (code, purpose, «این کد را به کسی ندهید.»).
- **Operator panel:** Short labels, what blank means or when changes go live, and full consequences for irreversible or customer-messaging actions («درخواست اطلاعات از مشتری» notes clock pause, notice and day-21 cancellation).

### Matching the exact code branch

- **Synchronous SMS vs. queued Telegram:** SMS.ir has accepted the send at «کد جدید را برایتان پیامک کردیم.»; Telegram is queued asynchronously before link status is known, so say «اگر حساب تلگرامتان به حساب کاربری متصل باشد، کد ورود را در ربات پرم‌شاپ می‌بینید.».
- **503 outage page:** Never promise «این مشکل روی سفارش‌های ثبت‌شده اثری ندارد.» — an error page cannot verify outage scope; offer retry or support instead.
- **Validator messages:** State the actual check («رمز عبور نباید فقط عدد باشد.», «شماره‌ی موبایل باید ۱۱ رقم باشد و با ۰۹ شروع شود.»).
- **Money owed vs. sent:** Owed refunds ask for a self-named card or Sheba and state the 1-working-day commitment in the future tense without implying money moved; zero paid share says «این خرید بازگشت وجهی ندارد.» (panel: «مبلغ بازپرداخت: ندارد.»), never «رایگان».
- **Unrequested delivery code:** Only a signed-in session triggers a delivery code, so warn «اگر خودتان این کد را نخواسته‌اید، ممکن است کس دیگری وارد حساب کاربری‌تان شده باشد. به پشتیبانی پیام بدهید.» instead of «کاری لازم نیست».
- **Delivery notice & bot footer:** Name the buyer's action («در صفحه‌ی سفارش کد را به ایمیل یا با پیامک بگیرید و همان‌جا وارد کنید.») and the consequence («پیام‌هایی که اینجا می‌نویسید به پشتیبانی نمی‌رسد.» beside the support button).

**Three reviewer mechanics:** check panel strings in the rendered panel because `locale/fa/LC_MESSAGES/django.po` overrides matching Python `msgid`s; keep model `help_text` within 18 words (`test_persian_register.py`); use a singular verb for inanimate plural subjects («تا این موارد درست نشود»).
