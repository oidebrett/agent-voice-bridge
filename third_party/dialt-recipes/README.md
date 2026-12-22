`telephony.py` is adapted from dialt-recipes
(https://github.com/TrelisResearch/dialt-recipes, commit e2a096e), files `src/dialt_recipes/telnyx.py`,
`src/dialt_recipes/telephony_audio.py` and `src/dialt_recipes/twilio.py`, under the Apache License 2.0
(LICENSE, NOTICE in this directory). Changes: the recipes' voice engine is removed; the Telnyx and Twilio
media sockets are merged into one `PhoneLine`; playback pacing pads a reply's last partial frame.
