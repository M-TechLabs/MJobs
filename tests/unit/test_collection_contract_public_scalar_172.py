from services.operations.progress import operation_public_record


def test_collection_contract_public_projection_refuses_caller_text():
    contract = {
        "expected_count": 2,
        "tail_key": "synthetic-private-key",
        "expected_tail": "synthetic-private-tail",
        "required_item_fields": ["synthetic-private-field"],
        "unknown": "synthetic-private-extra",
    }
    result = operation_public_record({"params": {"collection_contract": contract}})
    assert result["params"]["collection_contract"] == {"expected_count": 2}
    assert "synthetic-private" not in str(result)
    assert contract["expected_tail"] == "synthetic-private-tail"


def test_collection_contract_count_rejects_wrong_types_and_bounds():
    for value in (True, -1, 100_001, "2", 2.0, None):
        result = operation_public_record({"params": {"collection_contract": {
            "expected_count": value,
        }}})
        assert result["params"]["collection_contract"] == {}
