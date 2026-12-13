# Benchmark results

We replayed parts of three public benchmarks through Sparkie and scored them with each benchmark's own scorer.
The cleanest comparison keeps the voice model fixed and feeds both systems the same mixed Duplex-MPE audio.

| Duplex-MPE, one mixed track | GPT-Realtime-2.1 alone | Sparkie |
| --- | --- | --- |
| Speaks after one person asked another and paused | 50 of 50 | 0 of 50 |
| Stays silent in the moments before a request | 91% | 100% |
| Starts replying within 5 s of a request | 99% | 69% |
| Median time to start replying | 1.4 s | 3.4 s |

<p align="center"><img src="assets/duplex-mpe.png" alt="Duplex-MPE: Sparkie answers more requests correctly than published full-duplex speech models while staying silent when not addressed" width="560"></p>

Against published full-duplex speech models on [Duplex-MPE](https://arxiv.org/abs/2609.31948), Sparkie answered
56% of requests correctly on the benchmark's own input, against 44% for the best published model, and stayed silent
when not addressed 99.7% of the time. With a named track for each speaker, which is what Zoom gives it, it answered
74.5% correctly.

![MP-Bench accuracy and reply latency](assets/mp-bench.png)

Speaker names mattered most on [MP-Bench](https://arxiv.org/abs/2609.13076). With a named track for each speaker,
Sparkie's debate verdicts were acceptable 81% of the time, against 34% in an earlier run before we added names to
each transcript line and 57% for the best realtime agent in the paper. Without names, on the mixed track, Sparkie
did worse than the voice model alone, since turning mixed audio into anonymous text loses cues that a model
listening to the audio can still use. On
[PITCH](https://arxiv.org/abs/2610.25896), only 13% of Sparkie's prepared messages came before any moment the
participants had marked as welcome, against 46% on average for language models and 40% for people.

No benchmark covers long background work inside a live conversation, so we also ran Sparkie through more than a
dozen Zoom and simulated meetings of up to 30 minutes. In them it stayed out of side conversations, kept talking
while workers researched and drafted in parallel, restarted a running task as its owner changed the request, and
cancelled a draft the moment someone called it off. The main cost is speed, as Sparkie replies about two seconds
later than the voice model alone.

These numbers come from single runs on subsets of each benchmark, mostly with the December 7 version and GPT-6
Luna as the wake check; the current version runs the check with Jev on partial transcripts, which we have not yet
measured end to end.
