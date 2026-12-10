# MIT KEMAR measured HRIR attribution

Bill Gardner and Keith Martin, **HRTF Measurements of a KEMAR Dummy-Head Microphone**, MIT Media Lab, 1994.
Copyright 1994 MIT Media Laboratory. Miya uses their diffuse-field equalized, small-pinna compact measurements.

The authors' [distribution page](https://sound.media.mit.edu/resources/KEMAR.html) permits free use without restrictions, provided the authors are cited in research or commercial applications. This notice and the attribution in Miya's workbench and exported record retain that credit.

Sources reviewed December 10, 2026:

- [Dataset and permission](https://sound.media.mit.edu/resources/KEMAR.html)
- [Original documentation, coordinates and file format](https://sound.media.mit.edu/resources/KEMAR/hrtfdoc.txt)
- [FAQ: retained ITD, symmetry and diffuse-field equalization](https://sound.media.mit.edu/resources/KEMAR/KEMAR-FAQ.txt)
- [Diffuse-field WAV archive](https://sound.media.mit.edu/resources/KEMAR/diffuse.zip)

`manifest.json` records the archive checksum, subset checksum and exact derivation. Rebuild using `.venv/Scripts/python.exe scripts/prepare_asmr_hrtf.py`. The source download is only needed to rebuild assets; playback and rendering run offline.

The 37 directions span the front horizontal semicircle at 5° spacing. Positive azimuth points right; negative directions swap the original paired ears. The original 128-tap, 44.1 kHz measurements retain timing and level. The mannequin was measured at 1.4 m: these data do not measure intimate ear distance or this listener's ears. There is no elevation, rear field, headphone compensation, head tracking or general SOFA import.
