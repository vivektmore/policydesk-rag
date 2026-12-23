# Repairing a RAG assistant, one fix at a time

An assistant that answers tenants' questions from policy documents gets 14 of 23 answers right. Two fixes later it gets all 23. This page shows how the causes were found, what each fix changed, and what didn't help.

*This is our own reference build, not client work. The documents and questions are synthetic, and the faults were put in on purpose. The answers and scores are real: every answer below came from `gpt-6.1-terra`.*

## The complaint

> "It says it can't find things that are in our documents, and sometimes it quotes last year's fees."

## Finding the causes

We asked 30 questions: 23 that the documents answer and 7 that they don't. For each wrong answer, we compared what the search found with what the answer needed.

| Cause | Wrong answers | Example |
|---|---|---|
| The search found the right document but not the piece with the answer | 8 | **Asked:** What does it cost to have an old sofa picked up at Swanvik Commons?<br>**Answered:** "The provided source cuts off before stating the sofa pickup cost for Swanvik Commons. A separate excerpt lists $85 per item, but it does not identify the property."<br>**Right answer:** $60 |
| An old version of the document was still searchable | 1 | **Asked:** What is the pet deposit for one dog at Swanvik Terrace?<br>**Answered:** "The 2025 pet policy lists a refundable deposit of $380 for one dog at Swanvik Terrace. An undated policy lists $475, so please confirm the current amount with management."<br>**Right answer:** $475 |

The language model was not the problem. It never made up an answer to the 7 questions the documents don't cover. It was given incomplete or out-of-date text.

Documents were split every 300 characters, wherever that fell. This is where the sofa rule was cut. The price is in the next piece, which no longer says which building it is for:

```text
Piece 1:  ... ## Swanvik Commons ... ### Large items
          Pickup of a sofa, mattress or
Piece 2:  appliance costs **$60** for each item. Book it in the portal ...
```

Splitting alone explained five of the eight. In the other three, last year's copy of the document had also taken one of the two search results.

## Fixing them, biggest cause first

| Step | Right answers (of 23) | Out-of-date answers |
|---|---|---|
| As found | 14 | 1 |
| 1. Split documents by section and keep the heading | 17 | 6 |
| 2. Search only the current documents | **23** | **0** |

Each step was run three times with the same counts every time.

**Fix 1 corrected five answers and broke two that had been right.** The application fee and the price of a second parking space were right as found, and wrong after it. The total went up, but so did the number of out-of-date answers. On five questions the assistant now stated last year's figure as fact:

> **Asked:** How much is the late fee if my rent is late at Swanvik Terrace?
> **Answered:** "The late fee at Swanvik Terrace is $88 if rent is received after 11:59 PM on the 5th."
> **Right answer:** $120

On all five, the search returned last year's section for the right building and not this year's. Once each section was a clean piece, the old and new versions looked almost the same to the search. On a sixth question the assistant gave both figures and asked the tenant to check.

Looking only at the total, fix 1 seems like a plain improvement. Counting out-of-date answers separately showed that it wasn't safe to ship on its own.

**Fix 2 removed the old versions from the search**, and all 23 answers were right.

## Checking the fixes weren't tuned to the questions

Ten more questions were set aside and asked only at the end, of the assistant as found and with every fix in place. Seven of them have an answer in the documents.

| | Right answers (of 7) |
|---|---|
| As found | 4 |
| All fixes | **7** |

This was also the same in all three runs.

## What didn't help

We also tried two common fixes: adding keyword search with five results instead of two, and a stricter prompt that refuses without evidence and checks every citation. Neither changed the score here, because nothing was left to fix. This test can't say how much they would help on their own.

Policy Desk keeps both for other reasons: exact terms matter more in a larger set of documents, and a checked citation lets the reader see where an answer came from.

## Limits of this test

- It is small: 20 short documents and 40 questions.
- Scoring is by fixed rules, not by a second AI model: a right answer has every required fact and no out-of-date figure. An answer that gives both the old and the new figure counts as out of date.
- One of the 14 right answers as found is generous. In two of the three runs, the assistant gave the right notice period but said it couldn't confirm that it applied. The rules count that as right; a strict reader would say 13.
- The rule that recognises a refusal in plain words was widened after reading the answers, including the held-back ones, because it had missed some. The saved answers were then scored again. The right and out-of-date counts did not change.

## Run it yourself

You need Docker and an Azure OpenAI resource with a chat and an embedding deployment. The run uses its own temporary database and makes about 510 short chat calls.

```bash
cp .env.example .env   # set PROVIDER=azure and the AZURE_OPENAI_ values; leave AZURE_OPENAI_TEMPERATURE empty for gpt-6.1-terra
                       # and delete MIN_VECTOR_SIMILARITY and MIN_HYBRID_VECTOR_FLOOR
uv sync
uv run python -m scripts.repair_eval --order by_section,current_only,hybrid_top5,grounded
uv run python -m scripts.repair_eval --order by_section,current_only,hybrid_top5,grounded --held-back
```

The two deleted settings hold sample values for the offline `fake` provider; without them, the thresholds used here apply. A finished run replaces the results files in `evals/repair/`; add `--out FILE` to write somewhere else.

Measured on 2026-12-23 with `gpt-6.1-terra` and `text-embedding-3-small`. The [documents and questions](../evals/repair/), [every answer](../evals/repair/results.json), the [held-back answers](../evals/repair/results_held_back.json) and the [scoring rules](../scripts/repair_scoring.py) are in this repository.

## What we would check first on your assistant

1. **Collect 20 to 30 real questions** with the right answers, including a few your documents don't cover.
2. **Read what the search returned** for each wrong answer, before touching the prompt or the model.
3. **Look for old versions and duplicates** in the search index.
4. **Check how documents are split:** can each piece be understood on its own?
5. **Change one thing at a time**, and ask all the questions again after each change.

## Hire me

If your assistant gives wrong or missing answers:

- Upwork: [Hire me on Upwork](https://www.upwork.com/freelancers/~01415381fb8bfbf8bb)
- LinkedIn: [linkedin.com/in/vivektmore](https://www.linkedin.com/in/vivektmore/)
- Email: [vivektmore@gmail.com](mailto:vivektmore@gmail.com)
