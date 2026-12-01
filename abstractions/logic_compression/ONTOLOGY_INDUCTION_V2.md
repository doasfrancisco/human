# Ontology induction for logic

This is v2 of the algorithm in `ONTOLOGY_INDUCTION.md`. It makes a short summary of the logic in a `.human` file or in code. The summary has one line for each main part of the logic, as in `::: 3` of `top_human.human`.

v2 uses the method of the paper "Generative Ontology Induction" (GOI), arXiv 2607.16201. The PDF is `papers/2607.16201v1.pdf`. v2 changes the keep rule of the paper, because the paper is about text and not about logic.

## Why v2

The paper works for text. A document has parts, and a rule over the parts adds no new part. Thus the paper does not count the constraints.

Logic is different. In logic, the constraints are frequently the main idea. Two examples:

- The invariants of a B+ tree: the keys in each node are in order, and all leaves are at the same depth.
- The limits of this algorithm: GOI needs many documents of one class.

v1 drops each constraint. Thus the summary loses the rules and the warnings.

## Keep rule v2

Keep the class, property, dimension, process and constraint nodes.

Drop these nodes:

- Values: the line of their dimension holds them.
- Relations: the line of a node that they join holds them.
- A constraint that a kept line already holds. For example, the inputs of a dimension, or the guard of a process.

Keep a constraint if it is one of these:

| Constraint | It | Example |
|---|---|---|
| invariant | stays true after each process | all leaves of a B+ tree are at the same depth |
| guard | starts or stops a process | a full node splits |
| limit | tells the reader where the logic does not work | GOI does not work for one document |

## Algorithm v2

### 1. Induce the typed graph

Give the abstractions or the code to an LLM with the prompt of §3.3 of the paper.

The graph has 7 node types: class, property, value, dimension, relation, constraint and process. The process type is not in the paper.

In code, a parser can find 4 of the types:

| In the code | Node type |
|---|---|
| a class or a struct | class |
| a field | property |
| a public function | process |
| a call or a pointer | relation |

The LLM finds the dimensions, the values and the constraints, because the code does not name them. A dimension is a value that selects a branch, for example `len(keys)` compared with `order`. A constraint is a guard `if`, an `assert` or an invariant.

### 2. Keep the nodes

Use the keep rule v2. Put the nodes in this order: dimensions, classes, processes, constraints.

### 3. Write one line for each kept node

| Node | The line gives | Form |
|---|---|---|
| dimension | its inputs | `<x> is calculated using <a> and <b>` |
| class | its parts | `<x> has <a> and <b> inside <c>` |
| group | its names | `<x>: <name>, <name>, ...` |
| process | its goal and its guard | `<actor> does <goal>, and does <step> if <guard>` |
| invariant | the state and its cause | `<x> stays <state>, because <cause>` |
| limit | where it fails and what to do | `<x> does not work for <y>. Use <z>` |

Each line links to the abstraction or the piece that its node comes from.

### 4. Score the lines

```
NCS = kept nodes that the summary names / all kept nodes
```

If a dimension, a main class or a kept constraint is missing, add a line for it.

## Examples

### B+ tree

```
the fill of a node is calculated using its number of keys and the order of the tree
a B+ tree has keys and child pointers inside internal nodes, and keys and values inside leaves, and each leaf links to the next leaf
operations: search, insert, delete, range scan
insert puts the key in its leaf, and splits each full node up to the root
delete removes the key from its leaf, and borrows or merges each node with too few keys up to the root
the keys in each node stay in order, and all leaves stay at the same depth, because the tree grows and shrinks only at the root
```

The constraint "each node except the root has from ⌈order/2⌉ to order children" has no line. The fill line and the guards of insert and delete hold it.

The NCS is 14/15. The node that is not named is "node kind". The class line names its two values, internal node and leaf.

v1 gives the first 5 lines only. It loses the last line.

### ontology_induction.human

v2 on `::: 1` of `ontology_induction.human`:

```
a summary has one line for each top node of the typed graph that an LLM makes from a .human file, as in GOI
a node is kept or dropped using its type: class, property and dimension stay, and value, relation and constraint go
the form of a line is calculated using the type of its node, and NCS checks that the lines name each dimension and main class
examples: top_human.human, sync.human
GOI does not work for one document, and the LLM can give other names each time. Use the parts of one class
```

The last line is a limit, so v2 keeps it. v1 drops it. The 404 of the source code is not a limit of the logic, so v2 drops it.

## Limits

- An LLM can give different names and a different level of detail each time.
- The line between an invariant and a detail is not always clear. If a reader of the summary can break the logic without the constraint, it is an invariant.
