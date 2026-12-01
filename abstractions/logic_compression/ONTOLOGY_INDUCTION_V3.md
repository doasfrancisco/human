# Ontology induction with functions

This is v3 of the algorithm in `ONTOLOGY_INDUCTION.md` and `ONTOLOGY_INDUCTION_V2.md`. It makes a short summary of text or code, one level at a time. The same steps work for a `.human` file and for a code file.

v1 and v2 use the typed graph of the paper "Generative Ontology Induction" (GOI), arXiv 2607.16201 (`papers/2607.16201v1.pdf`). v3 uses an olog from the paper "Ologs: a categorical framework for knowledge representation", by David I. Spivak and Robert E. Kent, arXiv 1102.1889 (`papers/1102.1889.pdf`).

## Why v3

The graph of GOI has no function with more than one input, and it has no place for a fact. Thus v1 drops the constraints, and v2 needs a list of the constraints to keep.

A good summary line is a function:

- `a link state is calculated using its hash at the last compile and its current hash` is `link state(hash at the last compile, current hash) -> state`.
- `quicksort(a) -> a: the same elements, in order` is a function with its fact.

Text and code have the same shape: types, functions between the types, and facts about the functions.

## The olog

An olog has 3 parts (§2 of the paper):

| Part | In the paper | What it is | Example |
|---|---|---|---|
| type | a box | a noun that has instances | link, hash, array |
| function | an aspect, an arrow | "each X has exactly one Y", or "Y is calculated using X1 … Xn" | `link -> current hash` |
| fact | a commutative diagram | what comes out for what goes in, or two paths that give the same answer | the state is lit if the two hashes are the same |

A function with more than one input starts at a product type (§5.3 of the paper). For example, `(hash at the last compile, current hash) -> link state`.

The GOI nodes are parts of an olog:

| GOI node | In an olog |
|---|---|
| class | a type |
| property | a function from a type to one value |
| dimension | a function to a type that has a few values |
| value | one value of that type |
| relation | a function between two types |
| constraint | a fact |

## Algorithm v3

### 1. Find the types

Find each noun that has instances.

### 2. Find the functions

Find each "each X has exactly one Y" and each "Y is calculated using X1 … Xn". In code, the signatures give most of them. In text, the AI finds them.

### 3. Find the facts

Find what comes out for what goes in. In code, the guards, the asserts and the tests give most of them. An example of an input and its output is also a fact.

### 4. Hide the inside types

The visible types are the inputs and the outputs of the public functions. The public functions are the functions that the reader uses: the commands, the exported functions, or the algorithm itself.

To hide a type, join the two functions through it into one function. For example, `link -> row in human.json -> hash at the last compile` becomes `link -> hash at the last compile`.

A fact that names a hidden type goes down a level with that type.

### 5. Write the lines

Write one line for each function that stays: its signature and what it does. Write its facts below it as rules.

The AI does steps 1 to 3. Steps 4 and 5 are operations on the olog, so one olog gives the same lines each time.

## Levels

| Level | Hidden | Lines |
|---|---|---|
| `::: 3` | all types except the inputs and the outputs of the public functions | one line for each function, with no rules |
| `::: 2` | one layer of types less | each `::: 3` line, with its inside functions and its rules below it |
| `::: 1` | nothing | the full text or the code |

## Examples

### Quicksort

The types are array, range, position, element, and the loop counters `i` and `j`.

`::: 3` hides the range, the position, `i` and `j`. Quicksort, partition and the loop join into one function:

```
quicksort(a) -> a: the same elements, in order
```

`::: 2` hides `i` and `j` only:

```
quicksort(a, lo, hi): sorts a[lo..hi] in place
    fewer than 2 elements: no change
    else: partition, then quicksort a[lo..p-1] and a[p+1..hi]
partition(a, lo, hi) -> p: puts the pivot a[hi] at its final place p
    a[lo..p-1] ≤ a[p] < a[p+1..hi]
```

`::: 1` is the code.

### top_human.human

The types are the .human file, the block, the link, the target, the current hash, the hash at the last compile, the link state, the command, and the storage: `human.json`, `manifest.json` and the rows of `human_<name>.json`.

`::: 3` hides the target and the storage:

- `link -> row -> hash at the last compile` becomes `link -> hash at the last compile`.
- `link -> target -> bytes -> current hash` becomes `link -> current hash`.

The result is the `::: 3` of `top_human.human`:

```
.human has text and links inside ::: blocks
a link state is calculated using its hash at the last compile and its current hash
human cli commands: init, serve, fetch, login, watch, ack, sync
```

v1 gave NCS 7/11, because these lines do not name the 4 storage nodes. In v3, step 4 hides them on purpose.

## Limits

- The AI can find different types and functions each time. Steps 4 and 5 then give different lines.
- Step 4 needs the public functions. If a text has no command or exported function, use the algorithm or the process that the text tells about.
