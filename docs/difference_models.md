# Differences and CIM Difference Models

Two layers:

- `triplets.tools` compares and changes any triplets. It does not look at headers.
- `triplets.cgmes_tools` works with CIM difference models (`dm:DifferenceModel` of CGMES, `dcatcim:DifferenceSet` of the
  network codes). It finds the model of each difference model by its header.

## Any triplets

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
  one of them, for example in EQ and SSH, with the same `Type` row. The whole diff goes to this instance, so make the diff
  from the triplets of this instance only.
- Without `instance_id`, data with one instance keeps its `INSTANCE_ID`. With several instances a triplet is removed from
  all of them, and an added triplet has the `INSTANCE_ID` of the diff. A file that was parsed again has a new one, so its
  added triplets are then an instance of their own.
- A triplet to remove that the data does not have gives a warning in the log. A triplet to add that the data already has is
  not added again.
- A missing VALUE is `""` in the diff, so it is `""` after a rollback.
- On DuckDB the table changes in place, and `diff_triplets` gives a relation that reads the table again each time. Get its
  rows before you change the table: `diff = connection.diff_triplets(new_data).df()`.

## CIM difference models

```python
import pandas
import triplets
from triplets import cgmes_tools
from triplets.export_schema import schemas

data = pandas.read_RDF("EQ.xml")
difference = pandas.read_RDF("EQ_diff.xml")

# apply, and take it back
new_version = cgmes_tools.apply_difference_model(data, difference)
old_version = cgmes_tools.rollback_difference_model(new_version, difference)

# make a difference model of two versions, and write it
difference = cgmes_tools.generate_difference_model(data, new_version)
difference.export_to_cimxml(rdf_map=schemas.ENTSOE_CGMES_3_0_0_552_ED1, nested_graphs=True)
```

A difference model is three instances: the header, the removed statements and the added statements. See
[parsers.md](parsers.md#cim-difference-models).

### cim-diff

The command writes a difference model without any Python code:

```shell
cim-diff original.xml modified.xml --output diff.xml --rdf-map ENTSOE_CGMES_3.0.0_552_ED1
cim-diff original.zip modified.zip --output diff.zip --rdf-map ENTSOE_CGMES_3.0.0_552_ED1
```

- `--output` with a `.zip` name takes the difference models of all models, one XML file for each. Any other name is the XML
  file of the only one.
- `--rdf-map` is the path of an [export schema](export_schemas.md) or the name of a bundled one. Changes of a class or KEY
  that the schema does not have are left out, with a warning.
- When both inputs have one model, these two are compared, whatever their headers refer to. The difference model supersedes
  the header ID of the original. If they have no profile in common, there is a warning: `apply_difference_model` does not
  find the model then.
- With more models, [the headers decide](#which-model-changes). A model that is only in the changed input is left out, with
  a warning. One that is only in the original is left out too: a difference model cannot say that a model is removed.
- The text report is printed as always. `--stat` makes it short. It compares the triplets of all models together, so it does
  not show an object that moved from one model to another. The difference models have such a change.
- `--include`, `-ex` and `--keep-metadata` do not go with `--output`: a difference model has every change.
- If the inputs are the same, no file is written and the exit code is 0. If they differ and there is no difference model to
  write, for example when only values of the header changed, the exit code is 2. So it is when the schema does not have the
  class of the header.

### Which model changes

The header ID and the profile decide. Files of different profiles can have the same header ID.

| Function | The model has a profile of the difference model and |
|---|---|
| `apply_difference_model` | the header ID that the difference model supersedes (`Model.Supersedes`, `previousVersion`) |
| `rollback_difference_model` | the header ID of the difference model |

`generate_difference_model` compares each model of the new data with the old model that has the same `INSTANCE_ID`, else
with the one that has a profile of the new model, and the same header ID or the one that the new header supersedes.

One profile in common is enough: a difference model from bus-branch to node-breaker adds the operation profile to EQ. If the
other profiles are not the same, `apply_difference_model` and `rollback_difference_model` log a warning. The profiles are the
values of the first of these KEYs that both headers have: `Model.messageType`, `keyword`, `Model.profile`, `conformsTo`.

If there is no such model, or more than one, the difference model is left out, and the log has a warning. To choose the
model yourself, use `apply_triplets_diff` with `instance_id`.

`difference` can hold a chain of difference models, in any order: a difference model is applied after those that it
supersedes.

### The header

- After `apply_difference_model` the header has the ID and the values of the difference model. A KEY that the difference
  model does not have keeps its old value. The profiles are those of both: a difference model can name fewer profiles than
  the model has, and the export writes only objects of the profiles in the header.
- After `rollback_difference_model` the header has the ID of the superseded model again, and no `Model.Supersedes` or
  `previousVersion`. The other header values of the superseded model, such as its version, are not in a difference model.
  The header keeps those of the difference model.
- `generate_difference_model` takes the header of the new version and sets the ID of the old header as the superseded one.
  If both versions have the same header ID, the difference model gets a new ID. Give other values, such as `Model.version`
  and `Model.created`, as `metadata`: `{"Model.version": "2"}`. A new header without other changes gives a difference
  model without statements.
- The headers of other models do not change. After a new version of EQ, an SSH file still has the old ID of EQ in
  `Model.DependentOn`, so `get_loaded_models` does not put them together.

### Limits

- `cim-diff` and `content_hash` compare the triplets without their `INSTANCE_ID`, so they do not see which statements are
  removed and which are added: a difference model and its opposite are the same to them. Apply the difference models and
  compare the results.
- `dm:preconditions` are read and exported. `apply_difference_model` does not check them.
- A difference model needs its instances for `reverseDifferences` and `forwardDifferences`. If the header refers to one that
  the data does not have, the difference model is left out, with a warning.
- A difference model for two models, such as EQ and SSH in one file, is left out: it does not say which statement is for
  which model. If the data has only one of the two, that one gets all the statements. There is a warning when its
  profiles are not those of the difference model.
- `rollback_difference_model` leaves out a difference model that supersedes several models: it does not say which one of
  them was changed.
- `rdf:Description` in a file says nothing about the class of an object. The object keeps the `Type` it has in the model.
- An object without a class has the `Type` `Description`, as long as it has other statements.
- A statement in both properties changes nothing. So do the objects next to the header, and the statements about the header
  inside the properties.
- `generate_difference_model` gives nothing for a model that only the old data has.
- The data needs `INSTANCE_ID`: each full model is one instance, as the parsers give it.
- `validate_by_header` checks only the header of a difference model. The other instances have no header, they are in
  `skipped_shapes`. For CGMES the header always has findings: the RDFS calls the KEYs `DifferenceModel.forwardDifferences`,
  the files have `forwardDifferences`. Validate the new version of the model.
- The RDFS of the network codes has `forwardDifference` and `reverseDifference` as attributes. So N-Quads and SPARQL have a
  text there, not a reference to the `Statements` object.
