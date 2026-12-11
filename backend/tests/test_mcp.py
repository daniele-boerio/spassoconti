"""Server MCP: OAuth (registrazione → autorizzazione → token) e strumenti in sola lettura."""

import base64
import hashlib
import json
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urlparse

import pytest

import models
from routers import mcp

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
VERIFIER = "verificatore-segreto-lungo-abbastanza-per-pkce-0123456789"
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()


@pytest.fixture(autouse=True)
def _pulisci_codici():
    mcp._codici_usati.clear()


def _client(api):
    r = api.post("/mcp/oauth/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT]})
    assert r.status_code == 201, r.text
    return r.json()


def _login_blob(api, client):
    r = api.get(
        "/mcp/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client["client_id"],
            "redirect_uri": REDIRECT,
            "code_challenge": CHALLENGE,
            "code_challenge_method": "S256",
            "state": "xyz",
        },
    )
    assert r.status_code == 200, r.text
    assert "form-action 'self' https://claude.ai" in r.headers["content-security-policy"]
    inizio = r.text.index('name="login" value="') + len('name="login" value="')
    return r.text[inizio : r.text.index('"', inizio)]


def _codice(api, client, username="mario", password="password123", codice=""):
    r = api.post(
        "/mcp/oauth/authorize",
        data={"login": _login_blob(api, client), "username": username, "password": password, "codice": codice},
        follow_redirects=False,
    )
    return r


def _token(api, username="mario"):
    client = _client(api)
    r = _codice(api, client, username=username)
    assert r.status_code == 302, r.text
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["state"] == ["xyz"]
    r = api.post(
        "/mcp/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": q["code"][0],
            "redirect_uri": REDIRECT,
            "code_verifier": VERIFIER,
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
        },
    )
    assert r.status_code == 200, r.text
    return client, q["code"][0], r.json()


def _rpc(api, token, method, params=None, id_=1):
    r = api.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    return r.json()


def _tool(api, token, nome, **args):
    risposta = _rpc(api, token, "tools/call", {"name": nome, "arguments": args})
    risultato = risposta["result"]
    assert not risultato.get("isError"), risultato
    return json.loads(risultato["content"][0]["text"])


def test_scoperta_alla_radice(api):
    base = "http://testserver"
    r = api.get(base + "/.well-known/oauth-protected-resource/api/mcp")
    assert r.status_code == 200
    assert r.json()["resource"].endswith("/api/mcp")
    r = api.get(base + "/.well-known/oauth-authorization-server")
    assert r.json()["code_challenge_methods_supported"] == ["S256"]


def test_senza_token_401_con_resource_metadata(api):
    r = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert r.status_code == 401
    assert "resource_metadata=" in r.headers["www-authenticate"]
    r = api.post("/mcp", json={}, headers={"Authorization": "Bearer falso.falso"})
    assert r.status_code == 401


def test_flusso_completo_e_strumenti(api):
    mario = api.registra("mario")
    conto = api.post("/conti", json={"nome": "Banca", "saldo": 1000}, headers=mario).json()
    cat = api.post("/categorie", json={"nome": "Spesa"}, headers=mario).json()
    oggi = str(date.today())
    for importo, tipo in ((30, "USCITA"), (20, "USCITA"), (500, "ENTRATA")):
        r = api.post(
            "/transazioni",
            json={"importo": importo, "tipo": tipo, "data": oggi, "conto_id": conto["id"],
                  "categoria_id": cat["id"], "descrizione": "Esselunga"},
            headers=mario,
        )
        assert r.status_code == 200, r.text

    _, _, token = _token(api)
    access = token["access_token"]

    init = _rpc(api, access, "initialize", {"protocolVersion": "2025-06-18"})
    assert init["result"]["serverInfo"]["name"] == "spassoconti"
    nomi = {t["name"] for t in _rpc(api, access, "tools/list")["result"]["tools"]}
    assert {"conti", "movimenti", "totali_per_categoria", "budget"} <= nomi

    conti = _tool(api, access, "conti")
    assert conti["conti"][0]["saldo"] == "1450.00"
    # Il totale somma tutti i conti, compreso il Portafoglio virtuale dell'app.
    assert conti["totale"] == str(sum(Decimal(c["saldo"]) for c in conti["conti"]))

    mov = _tool(api, access, "movimenti", categoria="spesa", tipo="USCITA")
    assert mov["numero_movimenti"] == 2
    assert mov["totali_per_tipo"]["USCITA"]["somma"] == "50.00"

    # Netto per categoria, come la pagina Analisi: 500 - 50 = entrata netta.
    uscite = _tool(api, access, "totali_per_categoria")
    assert uscite["categorie"] == []
    entrate = _tool(api, access, "totali_per_categoria", lato="entrate")
    assert entrate["categorie"][0]["totale"] == "450.00"

    andamento = _tool(api, access, "andamento_mensile", mesi=2)
    assert andamento["mesi"][-1]["uscite"] == "50.00"
    assert andamento["mesi"][-1]["risparmio"] == "450.00"

    for nome in ("categorie", "budget", "ricorrenze"):
        _tool(api, access, nome)

    # Notifica: nessuna risposta.
    r = api.post("/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"},
                 headers={"Authorization": f"Bearer {access}"})
    assert r.status_code == 202


def test_dati_di_un_altro_utente_non_si_vedono(api):
    luigi = api.registra("luigi")
    api.post("/conti", json={"nome": "Di Luigi", "saldo": 999}, headers=luigi)
    api.registra("mario")
    _, _, token = _token(api, "mario")
    nomi = [c["nome"] for c in _tool(api, token["access_token"], "conti")["conti"]]
    assert "Di Luigi" not in nomi
    errore = _rpc(api, token["access_token"], "tools/call",
                  {"name": "movimenti", "arguments": {"conto": "Di Luigi"}})
    assert errore["result"]["isError"]


def test_conti_e_movimenti_cancellati_esclusi(api):
    mario = api.registra("mario")
    conto = api.post("/conti", json={"nome": "Vecchio", "saldo": 10}, headers=mario).json()
    assert api.delete(f"/conti/{conto['id']}", headers=mario).status_code in (200, 204)
    _, _, token = _token(api)
    assert _tool(api, token["access_token"], "conti")["conti"] == [] or all(
        c["nome"] != "Vecchio" for c in _tool(api, token["access_token"], "conti")["conti"]
    )


def test_password_errata_e_codice_monouso(api):
    api.registra("mario")
    client = _client(api)
    r = _codice(api, client, password="sbagliata")
    assert r.status_code == 401
    assert "Credenziali non valide" in r.text

    client, codice, _ = _token(api)
    r = api.post(
        "/mcp/oauth/token",
        data={"grant_type": "authorization_code", "code": codice, "code_verifier": VERIFIER,
              "client_id": client["client_id"], "client_secret": client["client_secret"]},
    )
    assert r.status_code == 400
    assert r.json()["error"] == "invalid_grant"


def test_pkce_sbagliato_rifiutato(api):
    api.registra("mario")
    client = _client(api)
    r = _codice(api, client)
    codice = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    r = api.post(
        "/mcp/oauth/token",
        data={"grant_type": "authorization_code", "code": codice, "code_verifier": "altro",
              "client_id": client["client_id"], "client_secret": client["client_secret"]},
    )
    assert r.status_code == 400


def test_redirect_non_registrato_rifiutato(api):
    client = _client(api)
    r = api.get("/mcp/oauth/authorize", params={
        "response_type": "code", "client_id": client["client_id"],
        "redirect_uri": "https://cattivo.example/cb", "code_challenge": CHALLENGE,
    })
    assert r.status_code == 400
    r = api.post("/mcp/oauth/register", json={"redirect_uris": ["http://cattivo.example/cb"]})
    assert r.status_code == 400


def test_refresh_e_revoca_con_token_version(api):
    api.registra("mario")
    client, _, token = _token(api)
    dati = {"grant_type": "refresh_token", "refresh_token": token["refresh_token"],
            "client_id": client["client_id"], "client_secret": client["client_secret"]}
    r = api.post("/mcp/oauth/token", data=dati)
    assert r.status_code == 200
    nuovo = r.json()["access_token"]
    assert _rpc(api, nuovo, "ping")["result"] == {}

    # "Esci da tutti i dispositivi" (o cambio password) alza token_version.
    with api.session_factory() as db:
        user = db.query(models.User).one()
        user.token_version += 1
        db.commit()
    r = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                 headers={"Authorization": f"Bearer {nuovo}"})
    assert r.status_code == 401
    assert api.post("/mcp/oauth/token", data=dati).status_code == 400


def test_utente_bannato_non_autorizza(api):
    from datetime import datetime, timezone

    api.registra("mario")
    with api.session_factory() as db:
        db.query(models.User).one().banned_at = datetime.now(timezone.utc)
        db.commit()
    r = _codice(api, _client(api))
    assert r.status_code == 401
    assert "disattivato" in r.text


def test_2fa_richiede_il_codice(api):
    import time

    import pyotp

    headers = api.registra("mario")
    segreto = api.post("/auth/2fa/setup", headers=headers).json()["secret"]
    r = api.post("/auth/2fa/enable", json={"code": pyotp.TOTP(segreto).now()}, headers=headers)
    assert r.status_code == 200, r.text
    client = _client(api)
    r = _codice(api, client)
    assert r.status_code == 401
    assert "codice" in r.text
    # Il codice del passo appena usato per attivare non vale due volte: il successivo sì.
    r = _codice(api, client, codice=pyotp.TOTP(segreto).at(time.time() + 30))
    assert r.status_code == 302, r.text


def test_controllo_conti_trova_le_anomalie(api):
    mario = api.registra("mario")
    conto = api.post("/conti", json={"nome": "Banca", "saldo": 100}, headers=mario).json()

    def tx(**campi):
        r = api.post("/transazioni", json={"conto_id": conto["id"], "tipo": "USCITA", **campi}, headers=mario)
        assert r.status_code == 200, r.text
        return r.json()

    tx(importo=15, data="2026-05-28", descrizione="Parrucchiere")
    tx(importo=15, data="2026-05-28", descrizione="parrucchiere ")
    spesa = tx(importo=10, data="2026-06-05", descrizione="Spesa Lidl")
    tx(importo=12, data="2026-06-04", tipo="RIMBORSO", descrizione="Rimborso", parent_transaction_id=spesa["id"])

    _, _, token = _token(api)
    esito = _tool(api, token["access_token"], "controllo_conti", data_inizio="2026-05-01", data_fine="2026-06-30")

    assert esito["saldi"]["ok"] is True
    anomalie = esito["anomalie"]
    assert anomalie["possibili_doppioni"]["numero"] == 1
    assert anomalie["possibili_doppioni"]["righe"][0]["volte"] == 2
    assert anomalie["rimborsi_oltre_la_spesa"]["righe"][0]["importo_netto_rimborsi"] == "-2.00"
    assert anomalie["rimborso_prima_della_spesa"]["righe"][0]["data_spesa"] == "2026-06-05"
    assert anomalie["senza_categoria"]["numero"] == 3
    assert esito["mesi"]["2026-05"]["uscita"] == "30.00"

    # Un saldo cambiato senza movimenti risulta come discrepanza.
    with api.session_factory() as db:
        c = db.query(models.Conto).filter(models.Conto.nome == "Banca").one()
        c.saldo = c.saldo + 5
        db.commit()
    esito = _tool(api, token["access_token"], "controllo_conti")
    assert esito["saldi"]["ok"] is False
    assert esito["saldi"]["discrepanze"][0]["differenza"] == "5.00"


def test_strumenti_di_scrittura(api):
    mario = api.registra("mario")
    banca = api.post("/conti", json={"nome": "Banca", "saldo": 1000, "default": True}, headers=mario).json()
    for categoria, sotto in (("Altro", "AI"), ("Abbonamenti", "Claude")):
        cat = api.post("/categorie", json={"nome": categoria}, headers=mario).json()
        r = api.post(f"/categorie/{cat['id']}/sottocategorie",
                     json=[{"nome": sotto, "categoria_id": cat["id"]}], headers=mario)
        assert r.status_code == 200, r.text
    _, _, token = _token(api)
    access = token["access_token"]

    strumenti = {t["name"]: t for t in _rpc(api, access, "tools/list")["result"]["tools"]}
    assert strumenti["conti"]["annotations"]["readOnlyHint"] is True
    assert strumenti["elimina_movimento"]["annotations"]["destructiveHint"] is True

    creato = _tool(api, access, "crea_movimento", importo=12.5, descrizione="OpenRouter",
                   conto="Banca", categoria="altro", sottocategoria="ai", data="2026-11-04",
                   chiave="pagamento-1")["creato"]
    assert creato["data"] == "2026-11-04" and creato["sottocategoria"] == "AI"
    # Stessa chiave: nessun doppione.
    di_nuovo = _tool(api, access, "crea_movimento", importo=12.5, chiave="pagamento-1")["creato"]
    assert di_nuovo["id"] == creato["id"]
    saldo = lambda: next(c for c in _tool(api, access, "conti")["conti"] if c["nome"] == "Banca")["saldo"]
    assert saldo() == "987.50"

    mov = _tool(api, access, "movimenti", data_inizio="2026-11-01", data_fine="2026-11-30")
    assert mov["movimenti"][0]["id"] == creato["id"]

    modificato = _tool(api, access, "modifica_movimento", id=creato["id"], importo=20)["modificato"]
    assert modificato["importo"] == "20.00" and modificato["categoria"] == "Altro"
    assert saldo() == "980.00"

    # Rinomina, sposta, elimina la voce rimasta vuota.
    _tool(api, access, "gestisci_categoria", azione="rinomina", categoria="Abbonamenti",
          sottocategoria="Claude", nuovo_nome="AI")
    errore = _rpc(api, access, "tools/call", {"name": "gestisci_categoria", "arguments": {
        "azione": "elimina", "categoria": "Altro", "sottocategoria": "AI"}})
    assert errore["result"]["isError"]  # ha ancora un movimento
    spostati = _tool(api, access, "sposta_movimenti", da_categoria="Altro", da_sottocategoria="AI",
                     a_categoria="Abbonamenti", a_sottocategoria="AI")
    assert spostati["movimenti_spostati"] == 1
    _tool(api, access, "gestisci_categoria", azione="elimina", categoria="Altro", sottocategoria="AI")
    nomi = {c["nome"]: c["sottocategorie"] for c in _tool(api, access, "categorie")["categorie"]}
    assert nomi["Altro"] == [] and nomi["Abbonamenti"] == ["AI"]

    _tool(api, access, "elimina_movimento", id=creato["id"])
    assert saldo() == "1000.00"
    assert banca["id"]


def test_scrittura_non_tocca_un_altro_utente(api):
    luigi = api.registra("luigi")
    conto = api.post("/conti", json={"nome": "Di Luigi", "saldo": 50}, headers=luigi).json()
    tx = api.post("/transazioni", json={"importo": 5, "tipo": "USCITA", "data": "2026-11-04",
                                        "conto_id": conto["id"]}, headers=luigi).json()
    api.registra("mario")
    _, _, token = _token(api, "mario")
    for nome, args in (("elimina_movimento", {"id": tx["id"]}),
                       ("modifica_movimento", {"id": tx["id"], "importo": 1}),
                       ("crea_movimento", {"importo": 1, "conto": "Di Luigi"})):
        errore = _rpc(api, token["access_token"], "tools/call", {"name": nome, "arguments": args})
        assert errore["result"]["isError"], nome
