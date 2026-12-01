# Ontology induction for summaries

This algorithm makes a short summary of a `.human` file. The summary has one line for each main part of the logic, as in `::: 3` of `top_human.human`.

## Source

The algorithm uses the method of the paper "Generative Ontology Induction: Domain-Agnostic Schema Discovery from Document Corpora Using Large Language Models", by Sergei Sergienko, arXiv 2607.16201, 2026. The PDF is `papers/2607.16201v1.pdf`.

The paper gives the first step: it changes a set of documents into a typed graph. The paper does not write a summary. Steps 2 to 4 below use other parts of the paper to make the summary.

## The keep rule

The Node Coverage Score in §4.2 of the paper keeps only the class, property and dimension nodes. It drops the other node types for these reasons:

- Values: "values are leaves consumed by their parent dimensions".
- Relations: "relations are realised as edge annotations".
- Constraints: "constraints describe rules that hold over other nodes".

A summary needs this keep rule. The paper uses the rule to score a document, not to write a summary.

## The algorithm

### 1. Induce the typed graph

Give the abstractions of the `.human` file to an LLM with the prompt of §3.3. The prompt asks for "the set of entities, dimensions, properties, and relationships that define this kind of document as a class".

The graph has these 6 node types: class, property, value, dimension, relation and constraint.

### 2. Keep the structural nodes

Keep the class, property and dimension nodes (§4.2). Drop the value, relation and constraint nodes.

Put the dimension nodes first, then the class nodes. This is the order of the layout in §3.4.

### 3. Write one line for each top node

Write one line for each top node. Use the pipeline view of §3.5 for the form of the line:

| Node | The line gives | Form |
|---|---|---|
| dimension | its inputs | `<x> is calculated using <a> and <b>` |
| class | its parts | `<x> has <a> and <b> inside <c>` |
| group | its names | `<x>: <name>, <name>, ...` |
| process | its goal and its guard | `<actor> does <goal>, if <guard>` |

Each line links to the abstraction that its node comes from.

### 4. Score the lines

Score the lines with the Node Coverage Score of §4:

```
NCS = structural nodes that the summary names / all structural nodes
```

If a dimension or a main class is missing, add a line for it.

## Examples

### top_human.human

The algorithm gives the `::: 3` of `top_human.human`:

```
.human has text and links inside ::: blocks
a link state is calculated using its hash at the last compile and its current hash
human cli commands: init, serve, fetch, login, watch, ack, sync
```

The NCS is 7/11. The 4 nodes that are not named are storage for the link state: the downloaded hash, `manifest.json`, `human.json` and the rows of `human_<name>.json`.

### sync.human

```
human sync finds the abstractions that link to a changed abstraction or piece, except the --source ones
a change is calculated using the snapshot at the hash at the last compile, or git HEAD, and the text now
one ai request updates the stale abstractions, and human checks the answer and tries again up to 4 times
```

## Limits

- GOI needs many examples of one class. A `.human` file is one document. Use the parts of one class as the examples, for example the 7 commands of `top_human.human`.
- The paper gives the source code at `github.com/cjsergienko/ontology-open`. GitHub answers 404 for it, so the full prompts are not available.
- An LLM can give different names and a different level of detail each time.
