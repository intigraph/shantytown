Signed-answer fixtures:

* `ask_signed_answers_v1.json`: exact `queries/ask_signed_answers_v1.json` from
  intigraph/camayoc commit a7ca8674cfcce01b1e2160d12cdeeec0835b1989, the head of
  intigraph/camayoc#496, which was not merged when this was written (2027-01-02).
  The definition that a deployment registers is a separate fact.

To see whether the copy is stale, compare it with a camayoc checkout:

    git -C <camayoc> show <commit>:queries/ask_signed_answers_v1.json |
      cmp - tests/fixtures/signed_answers/ask_signed_answers_v1.json

When the copy changes, change the commit here and the cases in
`tests/ask_answer_cases.py` with it. They are ported from the same repository.
