# Visual evidence without publishing recordings

Run `python -m unittest scripts.test_stream_quality_visual_cta scripts.test_stream_quality_delivery_evidence` from the repository root. These tests exercise repeated quotes, alternate frame selection and evidence validation without live inference.

For a live experiment, record two synthetic presentations outside the repository. Say the same phrase twice, pointing viewers to the link in a fictional profile. Show the link only at the second mention in one recording and omit it in the other. Process the clips separately. Keep each original MP4 and its own transcript.json and setups_deliveries.json from the pipeline. Do not substitute a plain text transcript or a hand-written timestamp list.

With a configured provider, FFmpeg and permission to transmit the frames, run this command for each output directory. Replace MODEL with a supported vision model.

```sh
python -m stream_quality.visual_cta outputs/demo --video demo.mp4 --provider agy --model MODEL
```

Inspect visual_cta_analysis.json. Compare the selected quote occurrence, frame times and visible elements. A missing sample is not proof that a link was absent. Do not publish frames, signed links or model payloads.
