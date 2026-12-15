# colab-agy-remote

یک پروژه آماده و ماژولار برای داشتن **سشن تقریباً همیشگی روی Google Colab** همراه با **Antigravity CLI (`agy`)** و **اتصال ریموت خودکار** (از طریق Antigravity Remote Control، Tailscale SSH، Cloudflare Tunnel، ngrok یا Web Terminal).

> **چرا این معماری؟**
> گوگل کولب به صورت طبیعی هر سشن را بعد از مدتی ریست می‌کند (و اسکریپت‌های ضد-Idle بر خلاف قوانین Colab هستند و ریسک بن شدن اکانت دارند). به جای دور زدن Colab، این پروژه کاری می‌کند هر بار که یک سشن جدید باز کردید و **Run All (`Ctrl+F9`)** زدید، در حدود **۳۰ تا ۶۰ ثانیه** تمام محیط، لاگین `agy`، تنظیمات، فایل‌های `/workspace`، کلیدهای SSH و تونل ریموت دقیقاً از آخرین وضعیت قبلی بازیابی شوند و آماده استفاده باشند.

---

## دکمه اجرای یک‌کلیک روی Colab

بعد از اینکه این ریپو را روی اکانت GitHub خودتان پوش کردید، می‌توانید لینک زیر را در مرورگر بوکمارک کنید:

```markdown
[![Open In Colab](https://colab.research.google.com/assets/colab-badge.svg)](https://colab.research.google.com/github/greyphoton/colab-agy-remote/blob/main/notebooks/launch_session.ipynb)
```

---

## معماری پروژه (GitHub + Google Drive)

- **GitHub (این ریپو):** نگهداری کانفیگ (`session.yaml`)، اسکریپت‌های بوت‌استرپ، قالب‌ها و نوت‌بوک یک‌کلیک.
- **Google Drive (`/content/drive/MyDrive/colab-agy-session/`):** نگهداری تمام وضعیت‌های ماندگار:
  - `state/home/` — پوشه `~/.gemini` (تاریخچه مکالمات، skills، rules، تنظیمات `agy`)، کلیددان `~/.local/share/keyrings` (توکن OAuth)، `~/.ssh`، `~/.gitconfig`، `~/.bash_history`، `~/.tmux.conf`
  - `state/ssh_host_keys/` — کلیدهای هاست `/etc/ssh/ssh_host_*` (تا هیچ‌وقت ارور `REMOTE HOST IDENTIFICATION HAS CHANGED` نگیرید!)
  - `state/tailscale/` — فایل `tailscaled.state` (تا در هر سشن جدید همان دستگاه و همان هاست‌نیم ثابت `colab-agy` آنلاین شود!)
  - `workspace/` — بکاپ و سینک خودکار پوشه کاری `/workspace` (فایل‌های اضافی مثل `.venv` و `node_modules` طبق `.syncignore` حذف می‌شوند)
  - `cache/bin/` — کش باینری‌های `agy`، `cloudflared`، `ttyd` و `uv` برای بازیابی زیر ۱ ثانیه
  - `cache/uv/` و `cache/huggingface/` — کش پکیج‌های پایتون و مدل‌ها بدون نیاز به دانلود مجدد
  - `snapshots/` — اسنپ‌شات‌های فشرده (`tar.gz`) برای بازگشت سریع در صورت خرابی تنظیمات

> **چرا روی دیسک لوکال Colab کار می‌کنیم و با `rsync` به Drive سینک می‌زنیم؟**
> نوشتن مستقیم SQLite، `git` و `gnome-keyring` روی FUSE گوگل درایو کند است و ممکن است فایل‌ها قفل یا خراب شوند. در این پروژه فایل‌ها هنگام شروع با سرعت بالا روی SSD محلی Colab کپی می‌شوند، یک دیمون پس‌زمینه هر ۳ دقیقه (و هنگام دریافت `SIGTERM` در زمان بسته شدن کانتینر) تغییرات را با `rsync` امن به Drive سینک می‌کند.

---

## راه‌اندازی اولیه (فقط یک بار!)

### ۱. پوش پروژه روی GitHub
1. یک ریپوزیتوری (عمومی یا خصوصی) به نام `colab-agy-remote` روی GitHub بسازید.
2. فایل [session.yaml](session.yaml) را مطابق نیاز خود ویرایش کنید (اسم دستگاه، ریپوهای Git، پکیج‌های پایتون و ارائه‌دهنده‌های ریموت).
3. داخل [notebooks/launch_session.ipynb](notebooks/launch_session.ipynb) مقدار `REPO_URL` را به آدرس ریپوی خودتان تغییر دهید و پوش کنید.

### ۲. تنظیم Colab Secrets (کلید 🔑 در منوی سمت چپ Colab)
هیچ توکن یا کلیدی را در GitHub قرار ندهید! فقط در بخش **Secrets** گوگل کولب ثبت کنید و تیک **Notebook access** را روشن کنید:

| نام Secret | الزامی؟ | کاربرد |
|---|---|---|
| `RCLONE_CONFIG_B64` | برای اکانت جداگانه | اتصال مستقیم به **Google Drive شخصی شما** حتی وقتی Colab روی اکانت Pro دیگری اجرا می‌شود (تولید با `.\local\setup_rclone.ps1`) |
| `SSH_PUBLIC_KEY` | توصیه‌شده | کلید عمومی سیستم خودتان (`~/.ssh/id_ed25519.pub`) برای SSH و Remote-SSH بدون پسورد |
| `TAILSCALE_AUTHKEY` | توصیه‌شده | کلید Reusable از [Tailscale Keys](https://login.tailscale.com/admin/settings/keys) برای هاست‌نیم **ثابت** `colab-agy` در تمام سشن‌ها |
| `CLOUDFLARE_TUNNEL_TOKEN` | اختیاری | اگر می‌خواهید دامنه ثابت Cloudflare داشته باشید (بدون این توکن، Quick Tunnel رایگان بالا می‌آید) |
| `GITHUB_TOKEN` | اختیاری | فقط اگر ریپوی پروژه یا ریپوهای `/workspace` شما Private هستند |
| `KEYRING_PASSWORD` | اختیاری | رمز رمزنگاری Keyring روی Drive (اگر خالی باشد به صورت خودکار و بدون رمز در محیط headless باز می‌شود) |
| `SSH_PASSWORD` | اختیاری | رمز SSH در صورتی که کلید عمومی نگذارید (اگر خالی باشد یک رمز تصادفی قوی تولید و نمایش داده می‌شود) |
| `TTYD_PASSWORD` | اختیاری | رمز ورود به ترمینال تحت وب (اگر خالی باشد رمز تصادفی تولید می‌شود) |
| `NGROK_AUTHTOKEN` | اختیاری | در صورت فعال کردن `remote.ngrok.enabled: true` |
| `GEMINI_API_KEY` یا `ANTIGRAVITY_API_KEY` | اختیاری | در صورت استفاده از احراز هویت با API Key |

### ۳. اجرای Colab روی اکانت Pro دیگر و اتصال به Google Drive شخصی شما

چون `drive.mount()` در Colab فقط Drive همان اکانتی را که نوت‌بوک روی آن باز است مانت می‌کند، این پروژه **هر دو روش رسمی** اتصال به Google Drive شخصی شما را به صورت بومی پشتیبانی می‌کند:

#### روش الف (توصیه‌شده): اتصال مستقیم با `rclone` (بدون مانت Drive اکانت Pro)
1. یک بار روی ویندوز خودتان اجرا کنید (مرورگر باز می‌شود — با **اکانت شخصی خودتان** لاگین کنید):
   ```powershell
   # حالت استاندارد (دسترسی کامل به Drive شما برای دیدن/آپلود فایل‌ها در وب):
   .\local\setup_rclone.ps1

   # یا حالت ایزوله (اگر اکانت Pro مشترک است — توکن فقط به فایل‌های ساخته‌شده توسط rclone دسترسی دارد و بقیه Drive شما را نمی‌بیند):
   .\local\setup_rclone.ps1 -IsolatedScope
   ```
2. مقدار `RCLONE_CONFIG_B64` به صورت خودکار در کلیپ‌بورد کپی می‌شود. آن را در بخش **Secrets** (کلید 🔑) در Colabِ اکانت Pro با نام `RCLONE_CONFIG_B64` وارد کنید و تیک **Notebook access** را بزنید.
3. تمام! از این به بعد نوت‌بوک اصلاً سراغ Drive اکانت Pro نمی‌رود و مستقیم با Google Drive خودتان سینک می‌شود. *(اگر می‌خواهید کل Drive شخصی شما روی `/content/my_drive` هم مانت شود، در [session.yaml](session.yaml) گزینه `storage.rclone.mount_personal_drive: true` را فعال کنید.)*

#### روش ب (سریع و بدون نصب `rclone`): پوشه اشتراکی + Shortcut
1. در Google Drive **شخصی خودتان** پوشه‌ای به نام `colab-agy-session` بسازید و آن را با اکانت Colab Pro به صورت **Editor** شیر کنید.
2. در Google Drive **اکانت Pro** وارد بخش **Shared with me** شوید، روی `colab-agy-session` راست‌کلیک کنید و **Organize -> Add shortcut** بزنید و داخل **My Drive** قرار دهید.
3. در Colab بدون تنظیم `RCLONE_CONFIG_B64` نوت‌بوک را اجرا کنید تا مستقیم داخل همان پوشه شیرشده ذخیره شود.

---

### ۴. اولین لاگین به Antigravity CLI (`agy`)
در **اولین سشن**، بعد از اتمام Run All:
1. از طریق **Web Terminal** (لینک چاپ‌شده در داشبورد خروجی) یا **SSH** وارد سشن شوید.
2. دستور زیر را اجرا کنید:
   ```bash
   agy-login
   ```
3. لینک Google OAuth نمایش داده‌شده را در مرورگر سیستم خودتان باز کنید، لاگین را تکمیل کنید، کد را وارد کنید و بعد از ورود به `agy` با دستور `/exit` خارج شوید.
4. اسکریپت `agy-login` بلافاصله Keyring و `~/.gemini` را روی Google Drive ذخیره می‌کند و سرویس `agy-remote` را داخل `tmux` بالا می‌آورد.

**از سشن دوم به بعد:** دیگر هیچ نیازی به لاگین مجدد نیست! هر بار `Run All` بزنید، `dbus` و `gnome-keyring` به صورت خودکار باز می‌شوند و `agy` آماده اتصال ریموت است.

---

## روش‌های اتصال ریموت به سشن

این پروژه همزمان چند روش اتصال ریموت را آماده می‌کند تا بسته به شرایط شبکه‌تان بهترین گزینه را انتخاب کنید:

1. **Antigravity Remote Control (بومی):**
   - وارد [antigravity.google](https://antigravity.google) شوید و دستگاه `colab-agy-main` را از لیست انتخاب کنید.
2. **Tailscale SSH (بهترین گزینه با آدرس ثابت):**
   - بعد از ثبت `TAILSCALE_AUTHKEY`، همیشه با یک دستور ثابت وصل می‌شوید:
     ```powershell
     .\local\connect.ps1 -Mode tailscale -HostName colab-agy
     ```
   - همچنین می‌توانید در **Antigravity IDE / VS Code Remote-SSH** به `colab-agy` وصل شوید (نمونه کانفیگ در [local/ssh_config.example](local/ssh_config.example)).
3. **Cloudflare Tunnel (رایگان و بدون نیاز به اکانت):**
   - دستور آماده `ssh -o ProxyCommand="cloudflared access ssh --hostname %h" root@...` در داشبورد خروجی چاپ می‌شود.
   - روی ویندوز یک بار `winget install Cloudflare.cloudflared` بزنید و سپس:
     ```powershell
     .\local\connect.ps1 -Mode cloudflare -HostName "<host>.trycloudflare.com"
     ```
4. **ترمینال تحت وب (`ttyd`):**
   - بدون نصب هیچ نرم‌افزاری، مستقیم از مرورگر موبایل یا دسکتاپ به لینک `https://...trycloudflare.com` وصل شوید و مستقیم داخل `tmux` متصل به `agy` قرار بگیرید!

---

## دستورات کاربردی داخل سشن Colab / SSH

| دستور | توضیح |
|---|---|
| `agy-attach` | اتصال مستقیم به سشن زنده `tmux` که `agy` در آن در حال اجراست |
| `agy-login` | انجام لاگین OAuth به صورت headless و سینک فوری به Google Drive |
| `colab-sync now` | سینک دستی و فوری `/workspace`، `~/.gemini` و Keyring به Drive |
| `colab-sync snap [label]` | گرفتن اسنپ‌شات فشرده روی Drive برای Rollback |
| `colab-sync list-snaps` | نمایش لیست اسنپ‌شات‌های ذخیره‌شده |
| `colab-sync restore-snap <file>` | بازیابی وضعیت از یک اسنپ‌شات قبلی |
| `session-status` | نمایش زنده وضعیت GPU، دیمون سینک، `agy` و لینک‌های ریموت |

---

## اجرای تست‌های پروژه (روی سیستم محلی)

```bash
python -m unittest discover -s tests -v
```
