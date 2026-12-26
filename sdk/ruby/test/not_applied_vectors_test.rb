# frozen_string_literal: true

require_relative "test_helper"

# Every Loom SDK checks a 2xx answer against the op's APPLIED_FIELDS row by one rule: each
# vector gives the missing fields and the error built from them. The vectors are the file
# the other SDKs read.
class NotAppliedVectorsTest < LoomTest
  VECTORS = File.expand_path("../../testdata/not_applied_vectors.json", __dir__)
  FILE_KEYS = %w[description vectors].freeze
  VECTOR_KEYS = %w[name op read_only applied payload headers answer raises].freeze
  RAISES_KEYS = %w[fields stored message].freeze

  def known!(object, keys, where)
    assert_kind_of Hash, object, where
    assert_empty object.keys - keys, "#{where} holds a key this reader does not know"
  end

  def test_each_vector_gives_its_outcome
    file = JSON.parse(File.read(VECTORS, encoding: "UTF-8"))
    known!(file, FILE_KEYS, "the vector file")
    refute_empty file.fetch("description")
    vectors = file.fetch("vectors")
    refute_empty vectors, "the vector file holds no vector"
    names = vectors.map { |vector| vector.fetch("name") }
    assert_equal names.uniq, names, "a vector name is repeated"
    vectors.each { |vector| check(vector) }
  end

  def test_an_entry_with_symbol_keys_is_sent
    checked = { "entries[].replaces" => "replaces_linked" }
    payload = { "entries" => [{ source_uri: "a", replaces: "b" }] }

    assert_equal %w[entries[].replaces], Loom::NotApplied.missing(checked, payload, { "written" => [] })
    assert_empty Loom::NotApplied.missing(checked, { "entries" => [{ replaces: nil }] }, { "written" => [] })
  end

  private

  def check(vector)
    name = vector["name"]
    known!(vector, VECTOR_KEYS, "vector #{name.inspect}")
    audience = Loom::NotApplied.audience?(vector.fetch("headers"))
    # A null row is the op's row in the generated table, as a call checks it.
    applied = vector.fetch("applied") || Loom::Generated::APPLIED_FIELDS.fetch(vector.fetch("op"), {})
    missing = Loom::NotApplied.missing(applied, vector.fetch("payload"), vector.fetch("answer"),
                                       audience_header: audience).map { |field| field.delete_prefix("entries[].") }
    raises = vector.fetch("raises")
    return assert_empty(missing, name) if raises.nil?

    known!(raises, RAISES_KEYS, "raises of #{name}")
    assert_equal raises.fetch("fields"), missing, name
    error = Loom::NotAppliedError.new(vector.fetch("op"), missing, !vector.fetch("read_only"), status: 200,
                                                                                               request_id: "rid-1")
    assert_equal [raises.fetch("stored"), "dependency", !raises["stored"], "NOT_APPLIED"],
                 [error.stored, error.category, error.retryable, error.code], name
    assert_equal raises["message"], error.message, name if raises.key?("message")
  end
end
