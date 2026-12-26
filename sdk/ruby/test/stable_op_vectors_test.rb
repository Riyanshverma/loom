# frozen_string_literal: true

require_relative "test_helper"

# The shared stable-op vectors: per op with a contract, one request per input field and one
# answer holding every output field. Each request goes through the generated group method of
# a client of the file's identity as keyword fields, which refuse a field the generated table
# lacks, and must reach the server as the body beside that identity; the answer must come
# back as sent. The other SDKs read the same file.
class StableOpVectorsTest < LoomTest
  VECTORS = File.expand_path("../../testdata/stable_op_vectors.json", __dir__)
  # The identity and session keys the client adds to every call; one a request's body holds
  # (an answer's `run_id`) is compared as sent.
  STAMPED = %w[org namespace agent user_id session_id run_id consumer].freeze

  def file
    @file ||= JSON.parse(File.read(VECTORS, encoding: "UTF-8"))
  end

  def test_every_op_of_the_file_is_in_the_generated_table
    refute_empty file.fetch("ops")
    file.fetch("ops").each do |vector|
      spec = Loom::Generated::OPS.fetch(vector.fetch("op"))
      assert_equal "stable", spec.maturity, vector.fetch("op")
    end
  end

  def test_each_request_is_sent_whole_and_each_answer_read_whole
    file.fetch("ops").each { |vector| check(vector) }
  end

  private

  def check(vector)
    op = vector.fetch("op")
    spec = Loom::Generated::OPS.fetch(op)
    requests = vector.fetch("requests")
    requests.each { respond_json(200, vector.fetch("response")) }
    group = client(**file.fetch("identity").transform_keys(&:to_sym)).op_group(spec.group)
    requests.each_with_index do |request, i|
      fields = request.fetch("body").transform_keys(&:to_sym)
      answer = group.public_send(spec.method_name, **fields)
      body = JSON.parse(@server.requests[i].body).except(*(STAMPED - request.fetch("body").keys))
      assert_equal [request.fetch("field"), request.fetch("body")], [request.fetch("field"), body], op
      assert_equal vector.fetch("response"), answer, "#{op} #{request.fetch("field")}"
    end
    assert_equal requests.map { "/v1/#{op}" }, @server.requests.map(&:path)
    @server.requests.clear
  end
end
