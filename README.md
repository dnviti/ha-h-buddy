<img src="custom_components/h_buddy/brand/icon.png" alt="" width="96">

# H-Buddy for Home Assistant

This integration connects [H-Buddy](https://github.com/dnviti/h-buddy), an open-source smart speaker you can build yourself, to Home Assistant. You talk to H-Buddy, and the assistant you choose answers.

- **Your own assistant.** Assist works out of the box, with a different pipeline for each speaker if you like. Other integrations can offer their own.
- **A real device.** Each speaker has a name, an area, a Talk button, a microphones switch and a media player for music, radio and announcements.
- **Room aware.** With Assist, "turn on the lights" means those in the area of the speaker.
- **Home network only.** The speaker holds no Home Assistant token, and connections from the internet are refused.

> [!WARNING]
> **No finished H-Buddy exists yet.** The [hardware project](https://github.com/dnviti/h-buddy) is a design preview, so this integration has been tested only with a [simulated board](docs/simulated-board.md), never with a real one.

## What you need

- Home Assistant 2026.12 or newer.
- An H-Buddy with firmware 0.5.0 or newer (protocol 2).
- An Assist pipeline with speech-to-text and text-to-speech, or another assistant that supports H-Buddy. A new Home Assistant has neither engine: add them in **Settings → Voice assistants**.
- An `https` address with a valid certificate that reaches Home Assistant **from inside your home**. See [Network](#network).

## Install

1. [![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dnviti&repository=ha-h-buddy&category=integration)
   Or add `https://github.com/dnviti/ha-h-buddy` in HACS as a custom repository of type *Integration*.
2. Download it and restart Home Assistant.
3. Open **Settings → Devices & services → Add integration** and choose **H-Buddy**. There is nothing to type.

An H-Buddy that is already on your network and still has its default name is also discovered.

## Pair a speaker

1. Open the web page of H-Buddy, for example `http://h-buddy-xxxx.local`.
2. In the assistant section, type the `https` address of your Home Assistant and save.
3. Start the pairing. The page shows a 6-digit code, valid for 5 minutes.
4. In Home Assistant open **Settings → Devices & services → H-Buddy → Add speaker** and type the code.
5. Choose the name and the assistant, then the pipeline or the permissions.

To change a speaker, open its menu in the same place and choose **Change speaker**. Changes apply at once, even while it is connected.

To revoke it, delete the speaker or its device. Its key stops working at once.

If H-Buddy is reset, pair it again: it is recognised and keeps its settings.

## Choose the assistant

| Assistant | What it may do | Confirmations |
|---|---|---|
| **Assist** | What you expose in **Settings → Voice assistants → Expose** | **None.** Assist carries out a command as soon as it understands it |
| **From another integration** | The switches you leave on for each speaker, within the limits of that integration | Decided by that integration |

> [!IMPORTANT]
> **H-Buddy does not recognise who is speaking.** Guests, children and the television can use everything the speaker can use. With Assist, think twice before you expose locks, doors or the alarm.

If the chosen assistant or pipeline disappears, the speaker answers with an error and Home Assistant shows a repair issue. It never switches to another assistant by itself.

Developers can add an assistant with one module: see [Writing an assistant](docs/writing-an-assistant.md).

## Entities

| Entity | What it does |
|---|---|
| Media player | Plays music, radio, media sources and announcements, with a queue |
| Talk | Does what the button on the device does: listens, cancels or stops |
| Microphones | Off means that H-Buddy does not listen, not even after a restart. It is a command of the program, not an electrical disconnection |
| Connected, Last contact | Diagnostics |

A speaker cannot press Talk or turn the microphones on by itself, whatever its assistant asks for.

## Network

H-Buddy always verifies the certificate, so a self-signed one does not work. Home Assistant accepts only boards that come from the home network. Two things follow.

**The address must lead to Home Assistant without leaving your home.** If you use a domain name, your router or DNS server must resolve it to the local address inside your home. Home Assistant Cloud addresses and tunnels do not work, because the connection arrives from outside.

**Behind a reverse proxy, Home Assistant must see the real address of the board.** Forward WebSocket connections, and add the address of your proxy to the trusted proxies in **Settings → System → Network**. Home Assistant imports the `http:` section of `configuration.yaml` only once: changes made there later do nothing.

If the proxy is not trusted, Home Assistant refuses its requests and writes it in the log. If the proxy does not send the address of the board at all, every connection seems to come from the proxy: H-Buddy can no longer tell your home from the internet.

## Privacy

- The wake word is recognised on the device. Until then no audio leaves it.
- After the wake word, the Talk button or a follow-up question, the audio goes to Home Assistant and from there **only to the assistant you chose**. With cloud engines in your Assist pipeline, the audio or the text goes to those providers. With local engines nothing leaves your home.
- This integration does not save audio and does not write audio or texts in the log. The text-to-speech of Home Assistant may keep the generated answers in its cache.
- Home Assistant keeps only a fingerprint of the key of each board. Each speaker acts as its own technical user, which cannot log in.
- Diagnostics contain no names, addresses or keys.

## Limits

- 60 questions an hour for each speaker.
- A question lasts at most 15 seconds, and an answer must arrive within 2 minutes.
- Three parts of an answer are read aloud, about 1,400 characters with Assist. The page of H-Buddy shows the first 600.
- Assist voice timers and the announcements of `assist_satellite` are not supported. Use the media player for announcements.
- A link to a device at home can be played by administrators and automations. Radio stations from public lists are kept on the internet.

## If something does not work

| What you see | What to do |
|---|---|
| **H-Buddy works only from the home network** | The connection arrives from outside, or the proxy is not trusted. See [Network](#network) |
| The board cannot connect | Check the address, the certificate and that the proxy forwards WebSocket connections. If the log of Home Assistant names an untrusted proxy, see [Network](#network) |
| **No H-Buddy is waiting** while pairing | The code expired or the board is not connected: start the pairing again on its page |
| **No speech-to-text** or **no text-to-speech** | Add the engine to the pipeline in **Settings → Voice assistants**, or choose another pipeline |
| **The user of H-Buddy is not right any more** | Its technical user was changed or assigned to a person: pair the speaker again |

For a bug report, download the diagnostics from **Settings → Devices & services → H-Buddy** and open an [issue](https://github.com/dnviti/ha-h-buddy/issues).

## How it was made

Most of the code, the tests and the texts were written with the help of AI (Claude).

**Tested:** automatic tests with Home Assistant 2026.12, and a simulated board against a running Home Assistant. **Not tested:** a real H-Buddy, and real speech engines in the cloud or at home.

Boards and integration talk through [protocol 2](https://github.com/dnviti/h-buddy/blob/main/docs/protocol.md).

## Licence

[MIT](LICENSE). The hardware and the firmware have [their own licences](https://github.com/dnviti/h-buddy/blob/main/LICENSE.md).
