"""Strumenti MCP che **scrivono**: creare, correggere, spostare ed eliminare movimenti,
e tenere in ordine categorie e sottocategorie.

Nessuna logica nuova: ogni strumento chiama la stessa funzione della rotta dell'app
(`create_transazione`, `update_transazione`, `migrate_transactions`, …). Così valgono
le stesse regole — filtro per utente, lock dei conti, saldo, netto dei rimborsi,
idempotenza — e un movimento creato dall'assistente è identico a uno creato a mano.
Gli `HTTPException` delle rotte diventano `ValueError`, che il server MCP restituisce
all'assistente come errore leggibile.

I riferimenti si danno per **nome** (conto, categoria, sottocategoria, tag), come negli
strumenti di lettura; i movimenti per **id**, che lo strumento `movimenti` ora riporta.
"""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Optional

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from models import Categoria, Conto, Sottocategoria, Tag, Transazione
from routers import categorie as r_categorie
from routers import sottocategorie as r_sottocategorie
from routers import transazioni as r_transazioni
from schemas import (
    CategoriaCreate,
    CategoriaMigrate,
    CategoriaUpdate,
    SottocategoriaCreate,
    SottocategoriaUpdate,
    TransazioneCreate,
    TransazioneUpdate,
)

TIPI = ("USCITA", "ENTRATA", "RIMBORSO", "RICARICA", "ACCANTONAMENTO")


def _oggi() -> date:
    """«Oggi» in Italia: il container gira in UTC, e dopo mezzanotte sarebbe ancora ieri."""
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Europe/Rome")).date()
    except Exception:  # tzdata assente nell'immagine: l'ora solare basta a non sbagliare giorno
        return (datetime.now(timezone.utc) + timedelta(hours=1)).date()


def _chiama(funzione: Callable, *args, **kwargs):
    """Una rotta dell'app chiamata da qui: i suoi errori HTTP diventano messaggi."""
    try:
        return funzione(*args, **kwargs)
    except HTTPException as e:
        raise ValueError(str(e.detail)) from None


def _nome(args: dict, chiave: str) -> Optional[str]:
    valore = args.get(chiave)
    if valore is None:
        return None
    testo = str(valore).strip()
    return testo or None


def _riga(db: Session, model, user_id: int, nome: str, extra=(), cosa: str = "") -> Any:
    riga = (
        db.query(model)
        .filter(model.user_id == user_id, func.lower(model.nome) == nome.lower(), *extra)
        .first()
    )
    if riga is None:
        raise ValueError(f"{cosa or 'Voce'} '{nome}' non trovata: usa `categorie` o `conti` per i nomi esatti")
    return riga


def _conto(db: Session, user_id: int, nome: Optional[str]) -> Conto:
    vivi = (Conto.deleted_at.is_(None),)
    if nome:
        return _riga(db, Conto, user_id, nome, vivi, "Conto")
    conti = db.query(Conto).filter(Conto.user_id == user_id, *vivi).all()
    predefinito = next((c for c in conti if c.default), None)
    if predefinito:
        return predefinito
    if len(conti) == 1:
        return conti[0]
    raise ValueError("Più conti e nessuno predefinito: indica `conto`")


def _categoria(db: Session, user_id: int, nome: str) -> Categoria:
    return _riga(db, Categoria, user_id, nome, cosa="Categoria")


def _sottocategoria(db: Session, user_id: int, categoria: Categoria, nome: str) -> Sottocategoria:
    return _riga(
        db, Sottocategoria, user_id, nome,
        (Sottocategoria.categoria_id == categoria.id,), f"Sottocategoria di {categoria.nome}",
    )


def _tag(db: Session, user_id: int, nome: str) -> Tag:
    return _riga(db, Tag, user_id, nome, cosa="Tag")


def _importo(valore: Any) -> Decimal:
    try:
        importo = Decimal(str(valore)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        raise ValueError("importo non valido") from None
    if importo <= 0:
        raise ValueError("importo deve essere positivo (il tipo dice se esce o entra)")
    return importo


def _data(valore: Any) -> date:
    try:
        return date.fromisoformat(str(valore)[:10])
    except ValueError:
        raise ValueError("data non valida: usa AAAA-MM-GG") from None


def _movimento(db: Session, user_id: int, id_: Any) -> Transazione:
    try:
        tid = int(id_)
    except (TypeError, ValueError):
        raise ValueError("id del movimento non valido") from None
    t = (
        db.query(Transazione)
        .filter(Transazione.id == tid, Transazione.user_id == user_id, Transazione.deleted_at.is_(None))
        .first()
    )
    if t is None:
        raise ValueError(f"Movimento {tid} non trovato")
    return t


def _descrivi(db: Session, t: Transazione) -> dict:
    def nome(model, id_):
        if id_ is None:
            return None
        riga = db.get(model, id_)
        return riga.nome if riga else None

    return {
        "id": t.id,
        "data": str(t.data),
        "tipo": str(getattr(t.tipo, "value", t.tipo)),
        "importo": f"{t.importo:.2f}",
        "descrizione": t.descrizione,
        "conto": nome(Conto, t.conto_id),
        "categoria": nome(Categoria, t.categoria_id),
        "sottocategoria": nome(Sottocategoria, t.sottocategoria_id),
        "tag": nome(Tag, t.tag_id),
        **({"rimborso_di": t.parent_transaction_id} if t.parent_transaction_id else {}),
    }


def _tassonomia(db: Session, user_id: int, args: dict, attuale: Optional[Transazione] = None) -> dict:
    """categoria_id/sottocategoria_id/tag_id dai nomi; "" (o null) toglie la voce.

    Una chiave assente lascia com'era. Cambiando categoria senza dire la
    sottocategoria, la vecchia si toglie: apparterrebbe a un'altra categoria.
    """
    valori: dict = {}
    if attuale is not None:
        valori = {
            "categoria_id": attuale.categoria_id,
            "sottocategoria_id": attuale.sottocategoria_id,
            "tag_id": attuale.tag_id,
        }

    categoria = None
    if "categoria" in args:
        nome = _nome(args, "categoria")
        categoria = _categoria(db, user_id, nome) if nome else None
        valori["categoria_id"] = categoria.id if categoria else None
        if "sottocategoria" not in args:
            valori["sottocategoria_id"] = None
    elif valori.get("categoria_id"):
        categoria = db.get(Categoria, valori["categoria_id"])

    if "sottocategoria" in args:
        nome = _nome(args, "sottocategoria")
        if nome:
            if categoria is None:
                raise ValueError("sottocategoria richiede una categoria")
            valori["sottocategoria_id"] = _sottocategoria(db, user_id, categoria, nome).id
        else:
            valori["sottocategoria_id"] = None

    if "tag" in args:
        nome = _nome(args, "tag")
        valori["tag_id"] = _tag(db, user_id, nome).id if nome else None
    return valori


# --- Movimenti ---------------------------------------------------------------


def tool_crea_movimento(db: Session, user_id: int, args: dict) -> dict:
    tipo = str(args.get("tipo") or "USCITA").upper()
    if tipo not in TIPI:
        raise ValueError("tipo non valido")
    conto = _conto(db, user_id, _nome(args, "conto"))
    dati: dict = {
        "importo": _importo(args.get("importo")),
        "tipo": tipo,
        "data": _data(args["data"]) if args.get("data") else _oggi(),
        "descrizione": _nome(args, "descrizione"),
        "conto_id": conto.id,
        **_tassonomia(db, user_id, args),
    }
    if args.get("conto_destinazione"):
        dati["conto_destinazione_id"] = _conto(db, user_id, _nome(args, "conto_destinazione")).id
    if args.get("rimborso_di") is not None:
        dati["parent_transaction_id"] = _movimento(db, user_id, args["rimborso_di"]).id

    chiave = _nome(args, "chiave")
    creata = _chiama(
        r_transazioni.create_transazione,
        TransazioneCreate(**dati), db=db, current_user_id=user_id,
        idempotency_key=chiave[:64] if chiave else None,
    )
    return {"creato": _descrivi(db, creata)}


def tool_modifica_movimento(db: Session, user_id: int, args: dict) -> dict:
    t = _movimento(db, user_id, args.get("id"))
    dati: dict = {
        "importo": t.importo,
        "tipo": str(getattr(t.tipo, "value", t.tipo)),
        "data": t.data,
        "descrizione": t.descrizione,
        "conto_id": t.conto_id,
        "conto_destinazione_id": t.conto_destinazione_id,
        "debito_id": t.debito_id,
        "parent_transaction_id": t.parent_transaction_id,
        **_tassonomia(db, user_id, args, attuale=t),
    }
    if "importo" in args:
        dati["importo"] = _importo(args["importo"])
    if "tipo" in args:
        dati["tipo"] = str(args["tipo"]).upper()
        if dati["tipo"] not in TIPI:
            raise ValueError("tipo non valido")
    if "data" in args:
        dati["data"] = _data(args["data"])
    if "descrizione" in args:
        dati["descrizione"] = _nome(args, "descrizione")
    if "conto" in args:
        dati["conto_id"] = _conto(db, user_id, _nome(args, "conto")).id
    if "rimborso_di" in args:
        dati["parent_transaction_id"] = (
            _movimento(db, user_id, args["rimborso_di"]).id if args["rimborso_di"] not in (None, "") else None
        )
    if dati["tipo"] != "RIMBORSO":
        dati["parent_transaction_id"] = None

    aggiornata = _chiama(
        r_transazioni.update_transazione, t.id, TransazioneUpdate(**dati), db=db, current_user_id=user_id
    )
    return {"modificato": _descrivi(db, aggiornata)}


def tool_elimina_movimento(db: Session, user_id: int, args: dict) -> dict:
    t = _movimento(db, user_id, args.get("id"))
    prima = _descrivi(db, t)
    _chiama(r_transazioni.delete_transazione, t.id, db=db, current_user_id=user_id)
    return {"eliminato": prima}


def tool_sposta_movimenti(db: Session, user_id: int, args: dict) -> dict:
    da_cat = _categoria(db, user_id, _nome(args, "da_categoria") or "")
    a_cat = _categoria(db, user_id, _nome(args, "a_categoria") or "")
    da_sub = _nome(args, "da_sottocategoria")
    a_sub = _nome(args, "a_sottocategoria")
    payload = CategoriaMigrate(
        old_categoria_id=da_cat.id,
        old_sottocategoria_id=_sottocategoria(db, user_id, da_cat, da_sub).id if da_sub else None,
        new_categoria_id=a_cat.id,
        new_sottocategoria_id=_sottocategoria(db, user_id, a_cat, a_sub).id if a_sub else None,
        old_tag_id=_tag(db, user_id, _nome(args, "solo_tag")).id if _nome(args, "solo_tag") else None,
    )
    esito = _chiama(r_categorie.migrate_transactions, payload, db=db, current_user_id=user_id)
    return {
        "movimenti_spostati": esito["transazioni_aggiornate"],
        "ricorrenze_spostate": esito["ricorrenze_aggiornate"],
        "nota": "Senza da_sottocategoria si spostano solo i movimenti della categoria "
        "che non hanno sottocategoria.",
    }


# --- Categorie e sottocategorie ----------------------------------------------


def _conta_uso(db: Session, user_id: int, **filtro) -> int:
    q = db.query(func.count(Transazione.id)).filter(
        Transazione.user_id == user_id, Transazione.deleted_at.is_(None)
    )
    for colonna, valore in filtro.items():
        q = q.filter(getattr(Transazione, colonna) == valore)
    return q.scalar() or 0


def tool_gestisci_categoria(db: Session, user_id: int, args: dict) -> dict:
    azione = str(args.get("azione") or "").lower()
    nome = _nome(args, "categoria")
    if not nome:
        raise ValueError("categoria è obbligatoria")
    sub = _nome(args, "sottocategoria")
    nuovo = _nome(args, "nuovo_nome")

    if azione == "crea":
        if sub:
            cat = _categoria(db, user_id, nome)
            esistente = db.query(Sottocategoria).filter(
                Sottocategoria.user_id == user_id, Sottocategoria.categoria_id == cat.id,
                func.lower(Sottocategoria.nome) == sub.lower(),
            ).first()
            if esistente:
                raise ValueError(f"'{sub}' esiste già in {cat.nome}")
            _chiama(
                r_sottocategorie.add_sottocategorie, cat.id,
                [SottocategoriaCreate(nome=sub, categoria_id=cat.id)], db=db, current_user_id=user_id,
            )
            return {"creata": f"{cat.nome} → {sub}"}
        if db.query(Categoria).filter(
            Categoria.user_id == user_id, func.lower(Categoria.nome) == nome.lower()
        ).first():
            raise ValueError(f"La categoria '{nome}' esiste già")
        _chiama(r_categorie.create_categoria, CategoriaCreate(nome=nome), db=db, current_user_id=user_id)
        return {"creata": nome}

    cat = _categoria(db, user_id, nome)
    if azione == "rinomina":
        if not nuovo:
            raise ValueError("nuovo_nome è obbligatorio per rinominare")
        if sub:
            riga = _sottocategoria(db, user_id, cat, sub)
            _chiama(
                r_sottocategorie.update_sottocategoria, riga.id, SottocategoriaUpdate(nome=nuovo),
                db=db, current_user_id=user_id,
            )
            return {"rinominata": f"{cat.nome} → {sub} ora si chiama {nuovo}"}
        _chiama(r_categorie.update_categoria, cat.id, CategoriaUpdate(nome=nuovo), db=db, current_user_id=user_id)
        return {"rinominata": f"{cat.nome} ora si chiama {nuovo}"}

    if azione == "elimina":
        # Prima i movimenti, poi la voce: eliminarla con dei movimenti attaccati
        # li lascerebbe senza categoria (o fallirebbe sul vincolo).
        if sub:
            riga = _sottocategoria(db, user_id, cat, sub)
            uso = _conta_uso(db, user_id, sottocategoria_id=riga.id)
            if uso:
                raise ValueError(f"{cat.nome} → {sub} ha ancora {uso} movimenti: spostali con `sposta_movimenti`")
            _chiama(r_sottocategorie.delete_sottocategoria, riga.id, db=db, current_user_id=user_id)
            return {"eliminata": f"{cat.nome} → {sub}"}
        uso = _conta_uso(db, user_id, categoria_id=cat.id)
        if uso:
            raise ValueError(f"{cat.nome} ha ancora {uso} movimenti: spostali con `sposta_movimenti`")
        _chiama(r_categorie.delete_categoria, cat.id, db=db, current_user_id=user_id)
        return {"eliminata": cat.nome}

    raise ValueError("azione deve essere crea, rinomina o elimina")


_RIFERIMENTI = {
    "conto": {"type": "string", "description": "Nome del conto; senza, il conto predefinito"},
    "categoria": {"type": "string", "description": "Nome esatto; \"\" la toglie"},
    "sottocategoria": {"type": "string", "description": "Della categoria indicata (o attuale); \"\" la toglie"},
    "tag": {"type": "string", "description": "Nome del tag; \"\" lo toglie"},
}

STRUMENTI_SCRITTURA = {
    "crea_movimento": (
        tool_crea_movimento,
        {
            "title": "Crea un movimento",
            "description": "Registra una spesa, un'entrata, un rimborso o un giroconto, con le "
            "stesse regole dell'app (saldo del conto, netto della spesa rimborsata). Senza data: "
            "oggi in ora italiana. Passa `chiave` (un id univoco del pagamento) per non "
            "crearlo due volte se la richiesta si ripete.",
            "inputSchema": {
                "type": "object",
                "required": ["importo"],
                "properties": {
                    "importo": {"type": "number", "description": "Positivo, in euro"},
                    "tipo": {"type": "string", "enum": list(TIPI), "default": "USCITA"},
                    "data": {"type": "string", "description": "AAAA-MM-GG"},
                    "descrizione": {"type": "string"},
                    **_RIFERIMENTI,
                    "conto_destinazione": {"type": "string", "description": "Solo per RICARICA/ACCANTONAMENTO"},
                    "rimborso_di": {"type": "integer", "description": "Solo per RIMBORSO: id della spesa rimborsata"},
                    "chiave": {"type": "string", "description": "Chiave di idempotenza, max 64 caratteri"},
                },
            },
        },
        {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False},
    ),
    "modifica_movimento": (
        tool_modifica_movimento,
        {
            "title": "Modifica un movimento",
            "description": "Corregge un movimento per id (lo dà `movimenti`): solo i campi "
            "passati cambiano. Cambiando categoria senza sottocategoria, la vecchia "
            "sottocategoria si toglie. Per trasformare un'entrata in rimborso: tipo RIMBORSO "
            "e rimborso_di con l'id della spesa.",
            "inputSchema": {
                "type": "object",
                "required": ["id"],
                "properties": {
                    "id": {"type": "integer"},
                    "importo": {"type": "number"},
                    "tipo": {"type": "string", "enum": list(TIPI)},
                    "data": {"type": "string", "description": "AAAA-MM-GG"},
                    "descrizione": {"type": "string"},
                    **_RIFERIMENTI,
                    "rimborso_di": {"type": ["integer", "null"]},
                },
            },
        },
        {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    ),
    "elimina_movimento": (
        tool_elimina_movimento,
        {
            "title": "Elimina un movimento",
            "description": "Elimina un movimento per id e ne storna l'effetto sul saldo. "
            "Chiedi conferma all'utente prima di usarlo.",
            "inputSchema": {"type": "object", "required": ["id"], "properties": {"id": {"type": "integer"}}},
        },
        {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True},
    ),
    "sposta_movimenti": (
        tool_sposta_movimenti,
        {
            "title": "Sposta movimenti tra categorie",
            "description": "Come 'Migra transazioni' dell'app: sposta tutti i movimenti (e le "
            "ricorrenze) da una categoria/sottocategoria a un'altra, i tag restano. Senza "
            "da_sottocategoria prende solo quelli della categoria senza sottocategoria.",
            "inputSchema": {
                "type": "object",
                "required": ["da_categoria", "a_categoria"],
                "properties": {
                    "da_categoria": {"type": "string"},
                    "da_sottocategoria": {"type": "string"},
                    "a_categoria": {"type": "string"},
                    "a_sottocategoria": {"type": "string"},
                    "solo_tag": {"type": "string", "description": "Sposta solo i movimenti con questo tag"},
                },
            },
        },
        {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True},
    ),
    "gestisci_categoria": (
        tool_gestisci_categoria,
        {
            "title": "Crea, rinomina o elimina categorie",
            "description": "Con sottocategoria agisce sulla sottocategoria di quella categoria, "
            "senza sulla categoria. Si elimina solo una voce senza movimenti: prima "
            "`sposta_movimenti`.",
            "inputSchema": {
                "type": "object",
                "required": ["azione", "categoria"],
                "properties": {
                    "azione": {"type": "string", "enum": ["crea", "rinomina", "elimina"]},
                    "categoria": {"type": "string"},
                    "sottocategoria": {"type": "string"},
                    "nuovo_nome": {"type": "string", "description": "Per rinomina"},
                },
            },
        },
        {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False},
    ),
}
