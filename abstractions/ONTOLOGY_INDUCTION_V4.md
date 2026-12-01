# Ontology induction with rules

This is v4 of the algorithm in `ONTOLOGY_INDUCTION.md`. It makes a short summary of a project that a reader understands on the first read. A few lines explain many facts.

v4 keeps the ontology of GOI (arXiv 2607.16201, `papers/2607.16201v1.pdf`) for the first half: the things, their dimensions and their values. The second half is new. It groups the outcomes by their cause and writes each group as one short rule in the words of the reader.

## Why v4

- The lines of v1, v2 and v3 told the method, or invented new words such as "the owner of a case". A reader had to decode them first.
- A list of facts is not a compression. In the test on outsourcing_latam, each line answered only its own question.
- A good line explains many outcomes. For example, "if the studio answers, a person takes the case" explains the warnings, the disputes and the DMCA claims.
- A test with 3 workers (outsourcing_latam, human, palini) found these problems:
  - The lines were too long, because each exception went in brackets.
  - A project can have more than one main thing.
  - "if … then" does not fit a sequence in time.
  - There was no check of the lines against the outcomes.

## Algorithm v4

### 1. Find the main things

A main thing is a thing that the system works on, for example a case, an order or a link. Take at most 3, the ones that most of the code works on.

### 2. List what can happen to each main thing

Find each outcome and the condition that causes it, with file:line. Read the branches, the states, the guards and the error paths. This list is the ontology of the main thing: the thing, its dimensions and their values.

### 3. Group the outcomes by their cause

Find the few conditions that explain most of the outcomes. This is the compression step. It is like a small decision tree: many outcomes, but only a few questions decide them.

### 4. Write the lines

| Line | Form |
|---|---|
| the first line | what the system is for, and its main things |
| a group of outcomes | `if <event>, then <what happens to the main thing>` |
| a sequence in time | `A → B → C` |
| names | a list, because names do not compress |

### 5. Keep each line short

A line has at most about 20 words. An exception or a list of causes goes to the level below.

### 6. Use the words of the reader

Invent no new concepts. If a newcomer does not know a project word, replace it, or explain it one time in a few words.

### 7. Remove the vague words

Each noun must be a thing that the reader can point at. Each verb must be an action on a main thing.

### 8. Check each line against its outcomes

Read each outcome of the group of the line. If the line is false for one outcome, change the line, or move the exception to the level below.

## Output

- The compression
- The level below: the exceptions and the causes that step 5 and step 8 moved down, under the line that they belong to.

## Limits

- Step 2 costs a lot of reading. A big project can have more than 100 outcomes.
- Two persons can choose different main things in step 1, and then they get different summaries.
