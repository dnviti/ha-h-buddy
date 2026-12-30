# Simulated board

`tools/simulated_board.py` behaves like an H-Buddy: it pairs, logs in, asks questions, plays the answer at the right pace and checks that Home Assistant respects the protocol. Use it to try the integration without the hardware. It needs Python 3.12 or newer and `aiohttp`.

```sh
pip install aiohttp

# Prints that it is waiting: now type 123456 in Home Assistant, under H-Buddy → Add speaker.
python tools/simulated_board.py --key ./board.key https://home.example.org pair 123456

# A written question. --then asks another one on the same link.
python tools/simulated_board.py --key ./board.key https://home.example.org ask "turn on the kitchen lights" --then "and turn them off"

# A spoken question, from a WAV file: PCM, 16 bit, mono, 16 kHz.
python tools/simulated_board.py --key ./board.key --save answer.wav https://home.example.org talk question.wav

# Waits for Talk to be pressed in Home Assistant, and answers that the microphones are off.
python tools/simulated_board.py --key ./board.key https://home.example.org button muted
```

- Run it from the home network: connections from outside are refused.
- `board.key` is the key of the board. Only you can read it. Delete the speaker in Home Assistant when you have finished, then the file.
- `--id` sets the MAC address, to simulate more than one board.
- For a Home Assistant without a certificate on your own computer, use an address like `http://127.0.0.1:8123`. A real H-Buddy accepts only `https`.

To make a WAV file from any recording:

```sh
ffmpeg -i recording.m4a -ac 1 -ar 16000 -c:a pcm_s16le question.wav
```
