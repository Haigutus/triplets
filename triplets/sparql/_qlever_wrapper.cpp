// Thin C++ shim around qlever's official embedding facade — see the header.

#include "_qlever_wrapper.h"

#include <stdexcept>

#include <iostream>
#include <random>

#include "absl/container/flat_hash_map.h"
#include "absl/strings/str_cat.h"
#include "arrow/array/builder_binary.h"

#include "_qlever_arrow_parser.h"
#include "engine/ConstructTripleGenerator.h"
#include "engine/ExportQueryExecutionTrees.h"
#include "engine/QueryExecutionContext.h"
#include "engine/QueryExecutionTree.h"
#include "global/RuntimeParameters.h"
#include "index/ExportIds.h"
#include "libqlever/Qlever.h"
#include "parser/ParsedQuery.h"
#include "parser/sparqlParser/DatasetClause.h"
#include "rdfTypes/RdfEscaping.h"
#include "util/CancellationHandle.h"
#include "util/Log.h"
#include "util/memorySize/MemorySize.h"

namespace {
struct NullBuffer : std::streambuf {
  int overflow(int c) override { return c; }
};
NullBuffer nullBuffer;
std::ostream nullStream(&nullBuffer);
}  // namespace

void QleverWrapper::set_quiet(bool quiet) {
  ad_utility::LogstreamChoice::get().setStream(quiet ? &nullStream : &std::cout);
}

static ad_utility::MediaType mediaTypeFromString(const std::string& name) {
  if (name == "sparqljson") return ad_utility::MediaType::sparqlJson;
  if (name == "turtle") return ad_utility::MediaType::turtle;
  if (name == "tsv") return ad_utility::MediaType::tsv;
  if (name == "csv") return ad_utility::MediaType::csv;
  throw std::invalid_argument("unknown media type: " + name);
}

void QleverWrapper::build_index(const std::string& input_file,
                                const std::string& index_basename,
                                const std::string& filetype, int memory_gb) {
  qlever::IndexBuilderConfig config;
  config.baseName_ = index_basename;
  config.memoryLimit_ = ad_utility::MemorySize::gigabytes(memory_gb);
  qlever::Filetype type =
      filetype == "ttl" ? qlever::Filetype::Turtle : qlever::Filetype::NQuad;
  config.inputFiles_.push_back({input_file, type, std::nullopt});
  qlever::Qlever::buildIndex(std::move(config));
}

void QleverWrapper::build_index_from_arrow(
    std::vector<std::shared_ptr<arrow::RecordBatch>> batches,
    TermMapping mapping, const std::string& index_basename, int memory_gb) {
  qlever::IndexBuilderConfig config;
  config.baseName_ = index_basename;
  config.memoryLimit_ = ad_utility::MemorySize::gigabytes(memory_gb);
  qlever::Qlever::buildIndex(
      std::move(config),
      [batches = std::move(batches), mapping = std::move(mapping)](
          const EncodedIriManager* encodedIriManager) mutable {
        return std::make_unique<ArrowTripleParser>(
            std::move(batches), std::move(mapping), encodedIriManager);
      });
}

QleverWrapper::QleverWrapper(const std::string& index_basename, int memory_gb) {
  qlever::EngineConfig config;
  config.baseName_ = index_basename;
  config.memoryLimit_ = ad_utility::MemorySize::gigabytes(memory_gb);
  config.persistUpdates_ = false;  // read-only usage
  engine_ = std::make_unique<qlever::Qlever>(config);
}

QleverWrapper::~QleverWrapper() = default;

namespace {

// Scope IRIs → SPARQL-protocol dataset clauses (`default-graph-uri`): the
// query runs against exactly the union of these graphs, taking precedence
// over any FROM inside the query text (which is therefore never modified).
// This is qlever's native protocol-dataset mechanism on parseAndPlanQuery.
std::vector<DatasetClause> datasetClauses(
    const std::vector<std::string>& scope_graphs) {
  std::vector<DatasetClause> datasets;
  datasets.reserve(scope_graphs.size());
  for (const auto& graph : scope_graphs) {
    datasets.push_back(
        {TripleComponent::Iri::fromIrirefWithoutBrackets(graph), false});
  }
  return datasets;
}

}  // namespace

std::string QleverWrapper::query(
    const std::string& sparql, const std::string& media_type,
    const std::vector<std::string>& scope_graphs) const {
  return engine_->query(
      engine_->parseAndPlanQuery(sparql, datasetClauses(scope_graphs)),
      mediaTypeFromString(media_type));
}

namespace {

void checkStatus(const arrow::Status& status) {
  if (!status.ok()) throw std::runtime_error(status.ToString());
}

std::shared_ptr<arrow::Array> finish(arrow::StringBuilder& builder) {
  std::shared_ptr<arrow::Array> array;
  checkStatus(builder.Finish(&array));
  return array;
}

// Inline replica of the (private) ExportQueryExecutionTrees::
// compensateForLimitOffsetClause: when the execution tree already applies
// LIMIT/OFFSET internally, the export must not apply the offset again.
LimitOffsetClause exportLimit(const ParsedQuery& parsedQuery,
                              const QueryExecutionTree& qet) {
  auto limit = parsedQuery._limitOffset;
  if (qet.handlesLimitOffset() != LimitOffsetHandling::NONE) {
    limit._offset = 0;
  }
  return limit;
}

}  // namespace

ArrowColumns QleverWrapper::select_arrow(
    const std::string& sparql,
    const std::vector<std::string>& scope_graphs) const {
  auto planned = engine_->parseAndPlanQuery(sparql, datasetClauses(scope_graphs));
  const auto& parsedQuery = planned.parsedQuery();
  const auto& qet = planned.queryExecutionTree();
  if (!parsedQuery.hasSelectClause()) {
    throw std::invalid_argument("select_arrow expects a SELECT query");
  }
  auto limit = exportLimit(parsedQuery, qet);
  const auto& selectClause = parsedQuery.selectClause();
  auto columnIndices = qet.selectedVariablesToColumnIndices(selectClause, true);

  ArrowColumns out;
  for (auto& variable : selectClause.getSelectedVariablesAsStrings()) {
    out.names.push_back(variable.substr(1));  // strip the '?'
  }

  // One utf8 builder per projected variable — decoded values go straight into
  // Arrow buffers (offsets + data + validity); unbound cells become nulls.
  std::vector<arrow::StringBuilder> builders(columnIndices.size());
  std::shared_ptr<const Result> result = qet.getResult(true);
  const auto& index = planned.queryExecutionContext().getIndex();
  uint64_t resultSize = 0;
  for (const auto& tableWithRange :
       ExportQueryExecutionTrees::getRowIndices(limit, *result, resultSize)) {
    const auto& table = tableWithRange.tableWithVocab_;
    for (uint64_t row : tableWithRange.view_) {
      for (size_t j = 0; j < columnIndices.size(); ++j) {
        if (!columnIndices[j].has_value()) {
          checkStatus(builders[j].AppendNull());  // variable never bound
          continue;
        }
        Id id = table.idTable()(row, columnIndices[j]->columnIndex_);
        // csv-mode decode: plain lexical values (IRIs bare, literals
        // unquoted, datatype dropped) — triplets are all-string
        auto value = ql::exportIds::idToStringAndType<true>(
            index, id, table.localVocab());
        checkStatus(value.has_value() ? builders[j].Append(value->first)
                                      : builders[j].AppendNull());
      }
    }
  }
  for (auto& builder : builders) out.columns.push_back(finish(builder));
  return out;
}

namespace {
// A quoted template literal in N-Triples form. qlever keeps it as the query
// wrote it (`'x'`, `"""x"""`, `'x'@en`, `'1'^^<iri>`). An unquoted number or
// boolean stays in Turtle shorthand, as qlever prints it.
std::string nTriplesLiteral(std::string_view written) {
  if (!written.starts_with('"') && !written.starts_with('\'')) {
    return std::string{written};
  }
  // the suffix after the closing quote: ^^<iri> (an IRI has no '^') or @lang
  // (a language tag has no '@')
  size_t end = written.size();
  if (written.ends_with('>')) {
    end = written.rfind("^^");
  } else if (written.back() != written.front()) {
    end = written.rfind('@');
  }
  return RdfEscaping::validRDFLiteralFromNormalized(
      absl::StrCat(RdfEscaping::normalizeRDFLiteral(written.substr(0, end)),
                   written.substr(end)));
}
}  // namespace

ArrowColumns QleverWrapper::construct_arrow(
    const std::string& sparql,
    const std::vector<std::string>& scope_graphs) const {
  auto planned = engine_->parseAndPlanQuery(sparql, datasetClauses(scope_graphs));
  const auto& parsedQuery = planned.parsedQuery();
  const auto& qet = planned.queryExecutionTree();
  if (!parsedQuery.hasConstructClause()) {
    throw std::invalid_argument(
        "construct_arrow expects a CONSTRUCT/DESCRIBE query");
  }
  auto limit = exportLimit(parsedQuery, qet);
  // Template literals in object position become placeholder IRIs with a
  // random part per call, so no stored IRI matches one; the output swaps each
  // back for its N-Triples form.
  auto constructTriples = parsedQuery.constructClause().triples_;
  absl::flat_hash_map<std::string, std::string> literals;
  const auto slot = absl::StrCat("<urn:triplets:construct-literal:",
                                 std::random_device{}(), std::random_device{}(), ":");
  for (auto& triple : constructTriples) {
    if (const auto* literal = std::get_if<Literal>(&triple[2])) {
      auto placeholder = absl::StrCat(slot, literals.size(), ">");
      literals.emplace(placeholder, nTriplesLiteral(literal->literal()));
      triple[2] = GraphTerm::Iri::fromIriref(placeholder);
    }
  }

  std::vector<arrow::StringBuilder> builders(3);
  uint64_t resultSize = 0;
  const auto& qec = planned.queryExecutionContext();
  // Mirrors the (private) ExportQueryExecutionTrees::
  // constructQueryResultToStringTriples and makeConstructEvaluationConfig;
  // `result` stays alive for the whole consumption of the lazy triple range
  // below.
  qlever::constructExport::EvaluationConfig config{
      qec.getIndex(), std::make_shared<ad_utility::CancellationHandle<>>(),
      qec, getRuntimeParameter<&RuntimeParameters::constructDeduplication_>()};
  std::shared_ptr<const Result> result = qet.getResult(true);
  auto rowIndices = ExportQueryExecutionTrees::getRowIndices(
      limit, *result, resultSize, constructTriples.size());
  auto triples = qlever::constructExport::ConstructTripleGenerator::
      generateStringTriples(constructTriples, qet.getVariableColumns(),
                            std::move(rowIndices), limit._offset, config);
  for (auto& triple : triples) {
    checkStatus(builders[0].Append(triple.subject_));
    checkStatus(builders[1].Append(triple.predicate_));
    // a bound literal arrives unescaped ("a"b"); N-Triples escapes it, as
    // qlever's own N-Triples export does
    std::string_view object = triple.object_;
    if (object.starts_with('"')) {
      checkStatus(builders[2].Append(
          RdfEscaping::validRDFLiteralFromNormalized(object)));
    } else if (auto found = literals.empty() ? literals.end() : literals.find(object);
               found != literals.end()) {
      checkStatus(builders[2].Append(found->second));
    } else {
      checkStatus(builders[2].Append(object));
    }
  }
  ArrowColumns out;
  out.names = {"subject", "predicate", "object"};
  for (auto& builder : builders) out.columns.push_back(finish(builder));
  return out;
}
