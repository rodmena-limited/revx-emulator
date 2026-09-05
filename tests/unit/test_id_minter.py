"""crypto-trader #47: venue ids must be unique across emulator restarts (the real venue's invariant)."""

from revx_emulator.matching.orders import IdMinter


def test_unseeded_minters_never_share_an_id_across_instances() -> None:
    a, b = IdMinter(0), IdMinter(0)
    ids_a = {a.order_id() for _ in range(50)} | {a.trade_id() for _ in range(50)}
    ids_b = {b.order_id() for _ in range(50)} | {b.trade_id() for _ in range(50)}
    assert not ids_a & ids_b, "a restart re-minted an id"
    assert len(ids_a) == 100, "ids repeat within one instance"


def test_unseeded_reset_does_not_re_mint_the_ids_already_handed_out() -> None:
    m = IdMinter(0)
    before = {m.order_id() for _ in range(20)}
    m.reset()
    after = {m.order_id() for _ in range(20)}
    assert not before & after


def test_seeded_minter_is_reproducible_and_seed_specific() -> None:
    assert [IdMinter(7).order_id() for _ in range(3)] == [IdMinter(7).order_id() for _ in range(3)]
    assert IdMinter(7).order_id() != IdMinter(8).order_id()
    assert IdMinter(7).deterministic and not IdMinter(0).deterministic


def test_explicit_nonce_pins_an_unseeded_minter() -> None:
    assert IdMinter(0, nonce="fixture").order_id() == IdMinter(0, nonce="fixture").order_id()
