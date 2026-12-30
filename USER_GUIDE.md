# Set up the voice assistant on your phone

Say "Hey Jarvis" to ask questions, call or text people, get directions, control music and more. Setup takes
about 15 minutes, and you only do it once. You need a Pixel running GrapheneOS.

**Ask your admin for these first:**

| What | Used in |
|---|---|
| The app, a file ending in `.apk` | Step 1 |
| **Realtime endpoint**, **Model id** and **Auth token** | Step 3 |
| The address of the phones page, ending in `/admin` | Step 4 |
| An account to sign in to that page | Step 4 |

Keep the auth token to yourself. It works like a password.

## 1. Install the app

1. Open the `.apk` file on your phone. If Android asks, allow installing apps from there.
2. Tap **Install**. If you're asked about network access, allow it. The app can't work without it.

For directions and maps, you also need a maps app such as Organic Maps.

## 2. Give it permission

Open **Voice Assistant**. Under **Setup & permissions**, tap the button in each row. When a row is
done, it says **Granted ✓** and its button turns gray.

<img src="docs/images/app-setup.png" alt="The setup checklist with every row marked Granted" width="320">

| Row | Why it's needed |
|---|---|
| Digital assistant app | Lets it listen for "Hey Jarvis", and start again after a restart. Choose **Voice Assistant** |
| Microphone | To hear you |
| Notifications | Android shows one while the assistant is listening |
| Phone actions | To look up contacts, call and text. Skip this if you don't want those |
| Display over other apps | Shows the assistant, and the **Cancel** button before a call or text |
| Unrestricted battery | Stops Android from turning it off overnight |

If Android says a setting is restricted, see [If something doesn't work](#if-something-doesnt-work).

## 3. Connect to the assistant

1. Scroll to **Server configuration** and enter the **Realtime endpoint**, **Model id** and **Auth token**
   exactly as your admin gave them.
2. If you like, write a few facts under **Standing instructions**, such as your name and how you like
   answers. They're sent at the start of every conversation.
3. Scroll to the bottom and tap **Save**.

<img src="docs/images/app-server.png" alt="Server configuration, with example details filled in" width="320">

**Try it:** say "Hey Jarvis", wait for the chime, and ask "What can you do?"

<img src="docs/images/app-conversation.png" alt="A conversation: your words on the right, the assistant's on the left, and Listening at the bottom" width="260">

## 4. Let it use your phone

This lets the assistant call, text, open maps and websites, and control music.

**Get a pairing code.** It's easiest to do this on a computer or another device, so your phone can scan
the code from its screen.

1. Open the phones page and sign in.
2. The first time, you'll see **Waiting for approval**. Tell your admin. The page opens by itself once
   they approve you.
3. Choose **Add phone** and give your phone a name.
4. Choose what the assistant may do on it. You can change this later.
5. Choose **Get pairing code**. It works once, for 10 minutes.

<img src="docs/images/admin-pairing-code.png" alt="The pairing code, as a QR code and as text" width="360">

**On your phone,** in Voice Assistant:

1. Scroll to **Device tools** and turn it on.
2. Choose **Tools server (works anywhere, no VPN)**.
3. Tap **Scan QR code** and point the camera at the code. If you can't scan it, type the **Server address**
   and **Pairing code** shown on the page, then tap **Pair**.
4. Check that the server name in the question is the one your admin gave you, then tap **Pair**.

<img src="docs/images/app-pair.png" alt="Device tools before pairing, with the Scan QR code button" width="320">

You're done when the phone says **Connected to …** and the page says your phone is paired and online. If your admin uses phone
certificates, it also says **verified by this phone's certificate** after a few seconds. The CN and serial number are for your admin.

<img src="docs/images/app-paired.png" alt="Device tools after pairing: connected, with the certificate's details" width="320">

**Try it:** say "Hey Jarvis, show me coffee shops nearby." For this, turn on **Share my location with the
assistant** under **Location** in the app. It's off unless you turn it on, and sends only your rough
position, within about 1 km, unless you also turn on **Precise location**.

## Everyday use

| To | Do this |
|---|---|
| Start | Say "Hey Jarvis", even with the screen off |
| Keep talking | Just talk. It listens for a few seconds after each answer |
| Interrupt | Start talking |
| End | Say "goodbye", tap the red stop button, or stay quiet |
| Type instead | Tap the keyboard button |
| Use another app while you talk | Shrink the assistant to a floating orb. Tap the orb to bring it back, or hold it to end |

Things to say:

- "Call Mom"
- "Text Alex saying I'm running late"
- "Navigate to 123 Main Street"
- "Pause the music"
- "Open the GrapheneOS website"

Before it calls, texts or opens an app, it counts down for 3 seconds. Tap **Cancel** to stop it.

<img src="docs/images/app-countdown.png" alt="The countdown before an app opens, with Cancel and Open now" width="320">

## Your phones page

Sign in at the same address to:

- change a phone's name, or what the assistant may do on it
- remove a phone you've lost or no longer use, which disconnects it at once
- see what the assistant did on your phone, under **Activity**

**If you lose your phone:** remove it on this page, and tell your admin, so they can also stop its access to
the assistant itself.

## What others can see

- The app listens for "Hey Jarvis" on the phone itself. Your voice is sent to your admin's server only
  during a conversation.
- Admins can see your phones and when the assistant did something on them, such as "Text" at 3:15. That
  list never includes who you contacted, what you wrote, or where you went.
- The assistant's own server handles your conversations. Ask your admin what it keeps.

## If something doesn't work

| Problem | Try this |
|---|---|
| "Hey Jarvis" does nothing | Check that **Digital assistant app** and **Microphone** have a ✓, and that **Wake word detection** is on |
| It stopped after restarting the phone | Unlock the phone once. If that doesn't help, set the **Digital assistant app** again |
| It chimes but never answers | Check the internet connection and the details in step 3. In Android's settings for the app, check that **Network** is allowed |
| Android says a setting is restricted | Open Android's settings for the app, tap ⋮ at the top, choose **Allow restricted settings**, then try again. Only do this for an app you got from your admin |
| The code doesn't work | It works once, for 10 minutes. Get a new one with **Add phone** |
| It answers, but can't call or open maps | Under **Device tools**, check for **Connected to …**. Then check on the phones page that the action is allowed |
| It says your phone's certificate wasn't accepted | Ask your admin to reset it. Tell them the **CN** shown there |
| It says your phone was removed | Pair it again (step 4) |
| No maps app opens | Install one, such as Organic Maps |

Still stuck? Tell your admin what you said, what happened, and about what time.

---

## For the admin

**Before someone starts:**

1. Add their account to the group in `OIDC_USER_GROUP` at your sign-in provider.
2. Send them the release `.apk`, never a debug build, which contains your server details.
3. Send the auth token privately.

**While they set up:** a number next to **People** on the phones page means someone is waiting. Check the
email address, then choose **Approve**.

**You can also do step 4 for them.** Once they're approved, choose **Add phone** and pick them under **Who
manages it**. For a child's phone, leave it on **Admins only**, or the child can change what the assistant
may do.

**When their phone is paired,** open **Assistants**, edit the assistant they talk to, and tick their phone. Until then,
the assistant can't use it.
