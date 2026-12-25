# Differences Between Two Versions

`triplets.tools` compares and changes any triplets. It does not look at headers.

```python
import pandas
import triplets

old_data = pandas.read_RDF("old.xml")
new_data = pandas.read_RDF("new.xml")

diff = old_data.diff_triplets(new_data)
new_version = old_data.apply_triplets_diff(diff)
old_version = new_version.rollback_triplets_diff(diff)
```

The diff has the columns `ID`, `KEY`, `VALUE` and `_merge`: `left_only` for a triplet that is only in the old data,
`right_only` for a triplet that is only in the new data. `INSTANCE_ID_OLD` and `INSTANCE_ID_NEW` tell where it is.
A changed value is one triplet of each kind.

| Function | Removes | Adds |
|---|---|---|
| `apply_triplets_diff(data, diff, instance_id=None)` | `left_only` | `right_only` |
| `rollback_triplets_diff(data, diff, instance_id=None)` | `right_only` | `left_only` |

- `instance_id` names the instance to change. Give it when the data has several files: the same object can be in more than
  one of them, for example in EQ and SSH, with the same `Type` row.
- Without `instance_id`, data with one instance keeps its `INSTANCE_ID`. With several instances a triplet is removed from
  all of them, and an added triplet has the `INSTANCE_ID` of the diff.
- A triplet to remove that the data does not have gives a warning in the log. A triplet to add that the data already has is
  not added again.
- On DuckDB the table changes in place.
