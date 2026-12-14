import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fastapi.testclient import TestClient

import app as rental_app
import auth


def test_cart_isolated_per_user_and_synced():
    rental_app.CARTS_DB.clear()
    client = TestClient(rental_app.app)

    assert client.get("/cart").status_code == 400
    assert client.get("/cart?user_id=alice@test.com").json()["items"] == []

    item = {"game": {"id": 1, "title": "Catan", "price_per_day": 25.0, "extra": "ignored"}, "days": 3}
    res = client.put("/cart?user_id=alice@test.com", json={"items": [item]})
    assert res.status_code == 200
    saved = res.json()["items"]
    assert len(saved) == 1 and saved[0]["days"] == 3 and "extra" not in saved[0]["game"]

    # Mesmo usuário em outro dispositivo vê o mesmo carrinho; outro usuário vê vazio
    assert len(client.get("/cart?user_id=alice@test.com").json()["items"]) == 1
    assert client.get("/cart?user_id=bob@test.com").json()["items"] == []

    # Duplicado e campos inválidos/gigantes são rejeitados; HTTPS com "--" é aceita
    assert client.put("/cart?user_id=alice@test.com", json={"items": [item, item]}).status_code == 422
    assert client.put("/cart?user_id=alice@test.com", json={"items": [{"game": {"id": 1, "title": "x" * 250}, "days": 2}]}).status_code == 422
    assert client.put("/cart?user_id=alice@test.com", json={"items": [{"game": {"id": 1, "title": "<script>x</script>"}, "days": 2}]}).status_code == 422
    assert client.put("/cart?user_id=alice@test.com", json={"items": [{"game": {"id": "abc"}, "days": 2}]}).status_code == 422
    assert client.put("/cart?user_id=alice@test.com", json={"items": [{"game": {"id": 1, "image_url": "http://169.254.169.254/latest"}, "days": 2}]}).status_code == 422
    assert client.put("/cart?user_id=alice@test.com", json={"items": [{"game": {"id": 1, "image_url": "https://cdn.example.com/box--cover.jpg"}, "days": 2}]}).status_code == 200

    # Limpar carrinho
    assert client.put("/cart?user_id=alice@test.com", json={"items": []}).json()["items"] == []
    assert client.get("/cart?user_id=alice@test.com").json()["items"] == []


def test_clear_cart_propagates_dynamodb_error(monkeypatch):
    rental_app.CARTS_DB.clear()
    rental_app.CARTS_DB["alice@test.com"] = {"user_id": "alice@test.com", "items": [{"game": {"id": 1}, "days": 2}], "updated_at": None}
    monkeypatch.setenv("USE_DYNAMODB", "true")
    monkeypatch.setattr(type(rental_app.repository), "carts_table", property(lambda self: object()))
    monkeypatch.setattr(rental_app.repository, "delete_cart", lambda uid: (_ for _ in ()).throw(RuntimeError("ddb down")))

    client = TestClient(rental_app.app, raise_server_exceptions=False)
    assert client.put("/cart?user_id=alice@test.com", json={"items": []}).status_code == 500
    assert "alice@test.com" in rental_app.CARTS_DB


def test_cart_uses_authenticated_sub_over_query():
    rental_app.CARTS_DB.clear()
    fake_user = auth.User(sub="sub-alice", email="alice@test.com", name="Alice")
    rental_app.app.dependency_overrides[auth.require_user] = lambda: fake_user
    try:
        client = TestClient(rental_app.app)
        item = {"game": {"id": 2, "title": "Azul", "price_per_day": 15.0}, "days": 2}
        res = client.put("/cart?user_id=forged-other-user", json={"items": [item]})
        assert res.status_code == 200
        assert res.json()["user_id"] == "sub-alice"
        assert "forged-other-user" not in rental_app.CARTS_DB
        assert len(client.get("/cart?user_id=forged-other-user").json()["items"]) == 1
    finally:
        rental_app.app.dependency_overrides.pop(auth.require_user, None)
