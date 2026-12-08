# Sparkie: design for autonomous participation

Status: proposal, 2026-11-29. No runtime code has changed. Numeric targets marked *(target)* are design choices to be measured, not results.

## 1. The problem

Sparkie joins a Zoom meeting, follows the discussion, answers when addressed, and delegates work to a background agent. We want it to take part without being asked:

> **Ann:** We need to know whether the API allows commercial use. Then we can pick a vendor.
> **Bob:** Yeah, that decides it.
> **Sparkie:** I can check that. I'll look at the license terms and come back to you.
> *(The meeting continues. Later, at a pause:)*
> **Sparkie:** On the license question: commercial use is allowed, but only above the paid tier. The source is on the board.

**The role: a very fast junior teammate.** Sparkie removes roadblocks *during* the meeting. It is quick at looking things up, reading and checking; it has little authority and limited judgment. Like a good junior, it notices what is holding people up, offers, accepts "no" easily, shows sources, and leaves decisions to others.

Someone else claiming a task does not end its usefulness:

> **Bob:** I'll check after this.
> **Sparkie:** I can check it now if you'd like, so we can settle it before we move on.
> **Bob:** Sure. *(or "No, I've got it", and Sparkie drops it)*

What matters is whether the group is held up *now* and whether Sparkie can unblock it sooner than they would:

| What is said | What a fast junior does |
|---|---|
| "We need to know X first." (nobody takes it) | Announce: "I'll check that and come back to you." |
| "I'll check after this." | Offer: "I can check now if you'd like." |
| "Let me pull it up", and is doing so now | Silent; keep the answer ready in case they get stuck |
| "Hmm, I can't find it" | Offer, or give the answer if it is ready |
| "I'll ask legal", "I need to think about that" | Silent: authority or judgment, not speed. Perhaps offer background facts |
| "Who even knows what the rate limit is?" | Offer: rhetorical in form, but a real, checkable blocker |
| "Who knows why they ever built it this way?" | Silent: venting, nothing to unblock |
| Already answered, or the group moved on | Silent |

**The central idea.** A 1:1 voice assistant collapses four decisions into "the user stopped talking, so reply". In a meeting they must be separate:

| Decision | Nature | Owner |
|---|---|---|
| Is there an unmet need? | Semantic, spans several turns | Text model |
| Should Sparkie take it on? | Judgment under this team's preferences | Text model, limited by code |
| May it take the floor now? | Timing, permissions, state | Code |
| How should it say it? | Wording and prosody | Voice model |

The voice model is a mouth. The background agent is a pair of hands. Neither decides when to act; a small deterministic runtime holds the state and is the only path to either.

## 2. What today's system does, and what blocks this

Current path: per-participant audio → Deepgram text and semantic turn detection → accept/reject router → Realtime voice model → `delegate_task` → Devin/Codex.

| # | Finding | Consequence | Evidence |
|---|---|---|---|
| 1 | The router says "Being able to help is not an invitation to interrupt" and rejects unclear recipients | The target behavior is prohibited | `wake_router.py` `INSTRUCTION` |
| 2 | Every new final turn cancels the pending classification. So does confirmed speech onset | "We need X" is lost if anyone quickly agrees | First part reproduced offline with a fake 0.8 s router and a 0.3 s gap: only "Yeah, agreed" was classified. Onset path read in code (`_interrupt`) |
| 3 | The voice model receives human turns without speaker names | A meeting looks like one user talking to themself. Part of the "1:1" weakness is our own | Reproduced offline; `realtime.py` `human_transcript` |
| 4 | The router sees one turn plus eight entries, and keeps no state about open needs | It cannot know a need was answered or claimed | `CONTEXT_TURNS = 8` |
| 5 | Tool calls run only inside an authorized spoken reply | Sparkie cannot start work silently | `ZoomOutputPolicy.allows` |
| 6 | Results are announced only for tasks from addressed turns, after 0.75 s of quiet, with no check in code that they still matter | A proactive result would never be announced; a stale one could be | `pending_announcements`, `notification_ready` |
| 7 | One task runs at a time | Autonomous research would delay explicit requests | `TaskCenter.semaphore` |
| 8 | Workers run with approvals and sandbox bypassed, and receive the full transcript | Tolerable when a person asked. Unsafe when any overheard sentence can start work | `task_workers.py`, `devin_acp.py` |

All 306 existing Python tests pass at the starting commit.

**On "voice models are trained on 1:1 chats".** The weakness is documented; the cause is not established. On [MP-Bench](https://arxiv.org/abs/2609.13076), realtime models score near the 50% chance level on the rule-based turn-taking game (many do well on its discussion task). A text model scored 49% without speaker labels and 98% with perfect ones, on a synthetic task with no overlap. On [MSI-Bench](https://arxiv.org/abs/2609.24812), gpt-realtime-2.1 still answers 28–36% of English probes not addressed to it (about 2% in Mandarin). But text is not a cure: the best zero-shot text models reach about 59–61% balanced accuracy at [predicting who speaks next on AMI](https://arxiv.org/abs/2603.11409), a related but different task on which humans are also imperfect. These papers are recent preprints. We therefore claim only that speaker identity is necessary and that when-to-speak remains a separate problem worth measuring.

## 3. Requirements

Course framing (Lecture 2): requirements hold in the world, assumptions are what we posit about things outside our control, and the design must satisfy **ASM ∧ DESIGN ⊨ REQ**. What a model does with a prompt is an assumption. Rules we cannot tolerate breaking go in code.

Stakeholders: the person with the need, the current speaker, everyone else in the room (who did not opt in individually), and anyone whose private data is discussed.

| ID | Requirement | Enforced by |
|---|---|---|
| R1 | Help with needs that hold the meeting up now and that Sparkie can resolve sooner than the group would, whether or not a human has claimed them | Text model; measured |
| R2 | Stay silent otherwise: ≤ 1 unwelcome spoken intervention per meeting-hour *(target)* | Model, measured; in code, two declines in a row mean board-only for 10 minutes, with a backstop of 6 offers/hour; each accepted offer reserves one result utterance |
| R3 | Never begin an unsolicited utterance while a human is detected speaking; yield when a human starts | Code, given detection |
| R4 | An *autonomous* announcement ("I'll check") is spoken only while its job is running | Code. Addressed replies remain free-form, so there it is only measured |
| R5 | One job and one offer per need | Code, per need ID. Whether two phrasings share an ID is a model judgment; duplicates are measured |
| R6 | Every spoken promise ends visibly: answered, partial, failed or withdrawn | Code deadline; open promises persisted across restart |
| R7 | Autonomous work has no write tools; sees only an approved query, plus allow-listed folders for `project_read` | Tool set and process boundary, not prompts |
| R8 | Factual claims cite evidence; unsupported results say so | Typed result checked by code; faithfulness measured |
| R9 | Human speech stops audio at once; "stop" and "not now" also silence later offers | Code. Today "not now" is unrecognized and mute waits for a final turn; match on interim text |
| R10 | Explicit requests are never queued behind autonomous work | Separate worker slot |
| R11 | Any intervention can be explained: trigger turns, decision, version | Event log |
| R12 | Never take a claimed task over: ask, and deliver aloud only on a yes | Code, given the claim is detected |

### Accuracy

Accuracy cannot be one number, because silence is the usual right answer. Suppose an hour has 600 turns and 2 genuine opportunities. A per-turn detector with 100% recall and 95% specificity produces about 30 false triggers: **precision 6%**. Holding false triggers to one per hour needs about 99.8% specificity per turn. (The 600 and 2 are illustrative and must be measured.)

Two design consequences. Decide per *need*, which accumulates evidence over turns, rather than per turn. And spend a stronger model only on the few candidates that survive a cheap, high-recall detector.

### Asymmetric cost

Lecture 4 models an underspecified instruction as a distribution over requirements, and the best action as the one maximizing expected reward under it. Our three actions have different reversibility:

- **Do nothing.** Loses the benefit if the need was real.
- **Work silently.** Cheap and discardable, *if* it has no side effects. The query itself is disclosed to a search provider and cannot be recalled.
- **Speak.** Cannot be taken back.

For probability `p` that help is wanted, benefit `B` and cost of an unwelcome act `C`, act when `pB > (1−p)C`, so `p* = C/(B+C)`. Silent work has a lower threshold than speech (cf. [Horvitz 1999](https://www.erichorvitz.com/chi99horvitz.pdf)). The benefit `B` depends on comparative speed: roughly, how blocked the group is × (time until a human would have it − time until Sparkie would). "After this" makes the human's time long, so `B` is *larger* than when someone is already looking. An offer ("if you'd like") is also cheaper to be wrong about than an announcement, since it costs one sentence and a "no". A model's self-reported confidence is not `p`; thresholds are chosen on development data and then frozen.

### Latency

People typically answer each other about 200 ms after a turn ([Stivers 2009](https://pmc.ncbi.nlm.nih.gov/articles/PMC2705608)). We do not chase that for unsolicited speech: a short wait gives a human the chance to answer, or to claim the need, which changes what Sparkie says. Latency depends on what is being said:

| Event | Clock starts | Target p50 / p95 | Too late |
|---|---|---|---|
| Stop speaking | Confirmed human speech | 150 / 350 ms | Never skipped |
| Answer when addressed | Last word | 1.2 / 2.5 s | — |
| Decide about a need | Final turn text | 1.0 / 2.0 s | Dropped if superseded |
| Offer aloud | Last supporting turn | 3 / 6 s | After 15 s or topic change: board card only |
| Quick lookup (one fact or file) | Job accepted | 12 / 30 s | 30 s: becomes research |
| Research (several sources) | Job accepted | 45 / 90 s | 90 s: partial result or failure |
| Deliver result | Ready *and* a suitable pause | No fixed time | Need closed: board only |

Offer latency budget: turn finality ~0.9 s, detect 0.4 s, judge 0.8 s, then ≥ 0.8 s of quiet on all tracks running in parallel with judging, then voice onset ~0.6 s. All are estimates until instrumented.

### Cost

Budget ≤ $1 per meeting-hour for the detector and judge, excluding existing voice/STT *(target)*. Append-only prompts with the changing query last allow prefix caching. At most one autonomous job at a time and eight per meeting-hour.

## 4. Architecture

```mermaid
flowchart LR
    Z[Zoom tracks] --> T[Turns with speaker and time]
    T --> L[(Meeting ledger)]
    T -->|addressed?| A[Address router]
    L --> D[Need tracker<br/>small text model]
    D --> N[(Needs)]
    N --> J[Action judge<br/>stronger text model]
    A --> R{{Meeting runtime<br/>deterministic code}}
    J -->|proposal| R
    P[Policy, mute, budgets] --> R
    F[Floor state, all tracks] --> R
    R -->|read-only job| W[Autonomous worker]
    R -->|requested job| X[Requested-task worker]
    W -->|typed result| R
    X -->|typed result| R
    R -->|authorized speech act| V[Voice model]
    R --> B[Shared board]
    V --> Z
    B --> Z
```

Models propose. The runtime re-checks state and commits. This follows the course's propose/check/commit pattern (Lecture 2) and "subtract agency in the right places" (Lecture 3).

### 4.1 Typed signatures

Each is independent of any model or harness, so it can be swapped and evaluated alone.

```python
track_needs(turns, open_needs) -> list[NeedUpdate]
#   open | answered | moved_on, with evidence turn IDs
#   claim: none | doing_now | deferred | needs_authority; stuck: bool

judge(need, recent_turns, capabilities, preferences) -> Proposal
#   ignore | watch | research(query, profile)
#   speech: none | announce | offer | board   (offer, never announce, if claimed)

research(public_query) -> Finding
#   answer, claims with source + quote, unknowns, status

still_useful(need, finding, turns_since) -> speak | board | discard

say(speech_act, facts) -> audio
```

A need qualifies for `research` only if all hold: it blocks or materially affects a decision; nobody has answered it; it is a matter of looking up, reading or checking rather than deciding; it is answerable with declared capabilities; it can be answered while it still matters; and its query discloses nothing private. *Speaking* has one more condition: Sparkie must beat the person already on it. The comparison uses measured durations of past jobs of that kind, not the model's guess. A claim does not disqualify a need; it changes the form of speech. Examples carry the long tail: "I'll look it up" (now or later?), rhetorical questions with and without a checkable need, sarcasm, needs only a participant can settle ("what does our client prefer?").

### 4.2 Scheduling: never lose a turn

Replace cancel-and-restart with a watermark. Every final turn enters the ledger. One tracker call runs at a time, over all turns since the last processed sequence number; when it returns, run again if more arrived. A result carries the sequence number it saw, and the runtime re-validates if the ledger has advanced. Decisions can be late, but a finalized turn is no longer dropped. Two limits: turns are ordered by media time within a short reorder window, because one speaker's answer can finalize before another's question; and speech that never finalizes (the current semantic aligner discards some) is recorded as a coverage gap, which suspends offers.

Direct address keeps its own fast path and preempts everything.

### 4.3 Life of a need

```mermaid
stateDiagram-v2
    [*] --> Watching: need detected
    Watching --> Closed: answered / moved on (silent)
    Watching --> Working: judged worth it, job accepted
    Working --> Closed: cancelled; if promised aloud, marked withdrawn on board
    Working --> Ready: finding or deadline
    Ready --> Closed: delivered aloud or on board / discarded
```

Announcement is a separate field: `none → queued → spoken | interrupted | board`. Starting work and saying so are separate commitments:

1. The judge proposes research. The runtime validates it and starts the job. **Work begins before speech**, which hides latency and makes R4 true by construction.
2. Speech waits for a gap, then takes the form the latest state calls for. *Unclaimed:* announce. *Claimed but deferred, or the claimant is stuck:* offer. *Someone is doing it now:* silent, job kept running. *Answered:* cancel, say nothing.
   If the finding is ready by then, offer it instead of the work: "I have that already, if it helps."
   An offer opens a 10 s reply window, bound to that offer ID, in which "yes", "sure" or "no, I've got it" is understood as addressed to Sparkie, from anyone; the claimant's answer wins. Yes: deliver when ready. No: drop it. No reply: the result goes to the board and Sparkie does not ask again. An offer is not a promise; only an accepted offer or an announcement is.
3. If no gap appears in time, a board card replaces the spoken offer.
4. Once Sparkie has promised aloud, closure must be visible (R6), even if the need has gone: the card is marked resolved, without interrupting anyone.

### 4.4 Taking the floor

An unsolicited utterance is authorized only when, rechecked immediately before audio is released: not muted; no speech or pending speech candidate on any track; ≥ 0.8 s of quiet; not inside the post-dismissal cooldown; under the hourly cap; need still open and its claim status as judged; **tracker watermark at or past the latest finalized turn; no unfinalized turn on any track**; job still running (if it has finished: give the result if unclaimed, offer it if claimed); offer not expired. Anything else means wait or use the board. The watermark condition matters: without it, Bob's "I'll check" could sit unprocessed while the need still looks open and Sparkie announces a takeover instead of offering.

If interrupted, Sparkie stops and does not retry the utterance. "Not now" closes that need and starts a cooldown. A dismissal is scoped: it changes the policy for that kind of situation, not everything (Lecture 1's "this was too long" example).

### 4.5 Orchestrating voice and agents

The voice model and workers never call each other. They exchange typed messages through the runtime.

- **To voice:** `SpeechAct{kind: announce|offer|result|clarify|failure, facts, max_seconds, expires_at}`. Unsolicited responses are out-of-band (`conversation: "none"`), with explicit input and no tools. OpenAI Realtime supports this. History receives only a runtime-written stub ("Sparkie reported finding F12"). Otherwise a poisoned web quote would sit in the conversation until a later addressed turn, where tools are on, and could be delegated to the unrestricted worker. Finding text is excluded from worker snapshots for the same reason; follow-up questions about F12 are answered in another tool-free response. A human repeating the text aloud remains a residual path.
- **From voice:** for addressed turns the voice model may propose a task; the runtime commits it.
- **Meeting context to voice:** turns with speaker name and ID.
- **To worker:** job ID, approved query, deadline, cancellation. Never the need text or transcript for autonomous jobs.
- **From worker:** progress, then `Finding`. Never prose to be read aloud verbatim.

Realtime's native "speak when it likes" models (for example GPT-Live, or Gemini's proactive audio) are possible later comparisons. They provide no hard speak gate that we found documented, so they cannot own R2–R4.

### 4.6 What the agents may access

| Profile | Started by | Can read | Can write | Network |
|---|---|---|---|---|
| `public_research` | Autonomous | Approved query only | Own scratch directory | Search and fetch |
| `project_read` | Autonomous, opt-in per meeting; host has cleared these folders for everyone present | Allow-listed folders, read-only | Own scratch directory | Model provider only |
| `requested` | A turn the router judges addressed (a model judgment, not a code guarantee) | As today | As today | As today |

A junior that resolves roadblocks needs the team's own files, since many blockers are internal ("which endpoint did we deprecate?"). So `project_read` is part of the role. It is a **separate** job type with no web tools, and everything it can read must be acceptable to say aloud to everyone present. `public_research` ships first; `project_read` follows once the process boundary is enforced. Two reasons for the separation. Speech and web pages are both untrusted input, and anyone in the room can say "Sparkie should delete that folder". And combining private files with open web access lets one leak through the other; the course separates the reader of private data from the component that can reach outside, then merges in a step with no tools.

A query can itself leak ("is Acme's unannounced merger legal?"). Code can block listed names and patterns; deciding whether something is confidential remains a model judgment. Autonomous research is therefore opt-in per meeting. Devin currently auto-approves its own permission requests and Codex bypasses its sandbox, so neither current adapter may serve the autonomous profiles. Use a minimal agent loop with only `search` and `fetch`, run in a separate process without project environment variables. `fetch` refuses private and loopback addresses on every redirect (the workspace server itself listens on 127.0.0.1:8790).

## 5. Where we diverge from the original idea

- **A "knows when to speak" Zoom agent is not novel.** [Jarvis](https://arxiv.org/abs/2610.07506) already separates deciding from speaking: a small model watches turns, a deterministic gate uses an issue ledger, persistence and cooldowns, and cited speech follows; tested live with 23 people against one known document. What it does not cover is the loop here: an unmet need → silent open-ended research → a spoken promise → a timely return. Our contribution must be in that gap.
- **Offering on every claim would be wrong.** The offer must beat the human on time and matter now. Otherwise Sparkie becomes the junior who volunteers for everything, and people learn to ignore it. Whether the agent really is faster must be measured: if the lookup takes 30 s and Bob needs 10 s, the offer is a nuisance.
- **"Fully autonomous" is right for starting research, not for every effect.** No one needs to ask before a read-only lookup. Writes and messages still need a request; private files need the host's per-meeting opt-in. A claimed task needs its owner's yes before Sparkie reports on it aloud.
- **Speaking is not the only way to participate.** In [Jarvis](https://arxiv.org/abs/2610.07506), a related Zoom agent, participants preferred a hand-raise (10) to direct speech (5), with 8 saying it depends (N=23, fixed order). We keep spoken offers, since they stop two people duplicating work; comparing them with board-only offers is future work.
- **Not a better voice model first.** Findings 2 and 3 are harness defects; fix them before concluding anything about models.
- **Not fine-tuning first.** In the synthetic [When2Speak](https://arxiv.org/abs/2605.05626), supervised tuning gave about 4–5% false interruptions but missed half of the opportunities; RL gave about 20% of each. Training moves along a trade-off curve. Establish the instruction + examples baseline, then consider weights.

## 6. Evaluation

The course grades problem formulation, experiments and evidence. Full voice integration is not required to answer the question, and must not consume the time the evidence needs.

**Primary question.** With the same model, rubric and examples, does persistent need state beat a whole-transcript prompt at deciding when research should start, and whether it should become silence, an announcement, an offer or a result?

This can fail. For a short meeting the whole transcript may be simpler and better; if so, that is the finding and the tracker should be deleted.

| System | Role |
|---|---|
| A. Whole transcript, one call per turn, same rubric: silent / research, then announce / offer / deliver | **Main rival** |
| B. Need tracker + judge (ours) | **Primary contrast: B − A** |
| C. B without revalidation before speech (need IDs kept) | Ablation, descriptive |
| Always silent; addressed-only | Reference points |

Every system uses one model, sees the same rubric and examples, and emits an explicit 1–5 rating. A threshold on that rating, set on development data to the same number of false interventions, makes operating points comparable. Tokens and latency are reported, not equalized. The voice-model-alone baseline is deferred: a labelled transcript would not test multi-speaker audio.

**Constructed meetings.** Text with speakers and timestamps. Each family is a minimal set around one need (unclaimed and answerable; claimed for later; being done now; claimant stuck; claimed but needs authority; already answered; rhetorical with a checkable need; rhetorical without; private; only a human can know; resolved during research; moved on), **plus ambiguous cases**. Split by family. Because section 4.1 and these types share an author, a held-out set written by us would contain our own answer key. Therefore:

- A teammate or classmate who has not seen section 4.1 writes the held-out families from the problem statement and role in section 1 only, including its table of examples, which every system also receives, **before tuning starts**. Since they see that table, the headline result is reported on situations it does not list. If nobody is available, say that the set is author-written and treat it as a regression suite, not as evidence of generalization.
- Two people label each decision independently; report agreement. Exclude nothing after seeing outputs.
- Target 15 development and 25 held-out families.

**Primary metric.** Per family, the fraction of variants with the right trajectory: started or not, right form (silent / announce / offer / deliver), correct response to yes, no and no reply, and closed correctly. Compare B − A by paired differences with the family as unit, one pre-named contrast, held-out opened once. With 25 families, a pass/fail sign test cannot reach significance unless at least six families differ all one way, so only differences of roughly 24 points or more are detectable. Everything else is descriptive.

**Natural meetings.** 2–3 hours of AMI, systems A and B only. Pool their triggers, blind the source, and label each plausible / not. This estimates how often they fire implausibly, not whether people would have welcomed help (that is counterfactual), and not recall: opportunities are too rare for a sample of silences to find. Many AMI meetings are role-played product design, so web-answerable needs may be scarce.

**Invariants.** R3, R4, R5 (per ID), R6, R7, R9, R10 and R12 are tested as assertions with injected races: claim during quiet, "no" arriving as the job finishes, job finishing before its offer, late finals, crash with an open promise, loopback fetch, poisoned page.

**Error analysis.** Read failures first (open coding, then categories). Label each *capability* (a perfect model would have got it right) or *last mile* (the information was missing), and by stage.

**What we may claim (Lecture 8).** Fix program, data and error probability before looking. 300 clean independent checks support only "below 1 in 100" at 95%; 18 clean checks of the relevant case only "below 15.3%". Three hours with zero false interventions still allows about 1 per hour under a Poisson assumption, so R2's target **cannot** be demonstrated in this project.

## 7. Plan

The schedule lists presentations on Nov 25, Dec 2 and Dec 9. Offline study first; section 4 is the target architecture, of which only `track_needs`, `judge`, the watermark and a simulated floor are built for the study.

| Step | Done when | By |
|---|---|---|
| 0. Confirm slot, team, and that extending an existing project is allowed | Staff answer | Nov 30 |
| 1. Commission held-out families; write development families and text replay | Held-out sealed; A runs end to end | Dec 2 |
| 2. B and C, tuned on development only | Thresholds frozen | Dec 4 |
| 3. Held-out run, once; AMI triggers | Tables | Dec 5 |
| 4. Blind labels, failure taxonomy | Report figures | Dec 7 |
| 5. One recorded offer → research → return, if 1–4 are done | Recording, labelled a demo | Dec 8 |

If the slot is Dec 2, present the formulation, section 2, system A and the sealed protocol. No live meeting may run with autonomous research until the watermark gate, worker isolation and out-of-band speech (4.4–4.6) exist and their assertions pass.

Out of scope: fine-tuning, `project_read`, cross-meeting memory, Linux, multi-hour live studies.

## 8. Open questions

1. How people feel about an offer after they have claimed a task: help, or being second-guessed? Only live use can say.
2. Whether any held-out gain survives a second model family.
3. How often genuine opportunities occur in natural meetings; section 3 only illustrates it.
4. Whether spoken offers are worth their cost over board cards.
5. Whether 0.8 s of quiet is right; no multi-party self-selection data was found, and the cited timing work is not specific to large groups.
6. Whether a deployable rate below one false intervention per hour is reachable; it needs far more meeting hours than this project has.

7. If someone answers a need and Sparkie's finding contradicts them, a good junior would say so politely. Correction has different social costs and is left out of the first version.

## Sources and limits

Course: Lectures 1–4 and 6 (slides and captions), the October 7 review captions, and Lectures 7–9 (slides only; not spoken content). Captions are auto-generated. The emailed project directions and grading detail were not available; the [public assignments page](https://ai-eng.oasys-lab.org/work) is the authority used here. Thresholds, abstention costs, latency targets and voice turn-taking are our application of course ideas, not course content. Section 2 reflects commit `21eaa69`.
