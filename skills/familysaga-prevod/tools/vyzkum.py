#!/usr/bin/env python3
"""Nahraje do FamilySaga výzkum z nástroje Rodokmen (složka s data/osoby.py, zaznamy.json, vyrezy/ ...).

Použití (ze složky výzkumu):
    python -I -X utf8 <skill>/tools/vyzkum.py . --rod novakovi          ukáže, co by nahrál
    python -I -X utf8 <skill>/tools/vyzkum.py . --rod novakovi --ano    opravdu nahraje (po souhlasu uživatele)
    python -I -X utf8 <skill>/tools/vyzkum.py . --rod novakovi --stav   má appka poslední uložený stav výzkumu?
    python -I -X utf8 <skill>/tools/vyzkum.py . --rod novakovi --ano --jen-kdyz-chybi
        nahraje, jen když appka poslední stav nemá; když se to nedá zjistit, skončí kódem 2 s upozorněním
        (pro toho, kdo nahrávání trvale odsouhlasil, třeba háček po commitu)

--rod je označení rodokmenu z adresy appky (familysaga.eu/rod/<označení>). Adresa appky a přístupový klíč:
proměnné FAMILYSAGA_URL a FAMILYSAGA_KLIC, jinak soubor ~/.familysaga.json (vytvoří ho appka v Nastavení
rodokmenu, oddíl Nahrávání z výzkumu). Bez adresy se nahrává na https://familysaga.eu.

Nahrává se vždy celý stav výzkumu, appka sama pozná, co je nové. Výzkum se nemění.

Je-li složka gitový repozitář (nástroj Rodokmen ukládá commity), čte se stav POSLEDNÍHO COMMITU a z historie
se určí, kdy která osoba a zápis přibyly: rodina pak v appce vidí novinky po jednotlivých dnech bádání.
Bez gitu se nahraje to, co je právě na disku, jako jedna aktualizace.
"""
import argparse, hashlib, json, os, re, shutil, subprocess, sys, tempfile, unicodedata, zipfile
import urllib.error, urllib.request
import xml.etree.ElementTree as ET

for _s in (sys.stdout, sys.stderr):
    if hasattr(_s, "reconfigure"):
        _s.reconfigure(encoding="utf-8", errors="replace")

SOUBORY = ["osoby.py", "zaznamy.json", "prepisy.json", "svazky.json", "dokumenty.json",
           "mista.json", "stavby.json", "zvyrazneni.json", "web.json", "zajimavosti.md", "appka.json"]


def git(projekt, *args, binarne=False):
    r = subprocess.run(["git", "-C", projekt, *args], capture_output=True)
    if r.returncode != 0:
        return None
    return r.stdout if binarne else r.stdout.decode("utf-8", "replace")


def soubor_v_commitu(projekt, commit, jmeno):
    if commit is None:  # bez gitu: to, co je na disku
        cesta = os.path.join(projekt, "data", jmeno)
        return open(cesta, encoding="utf-8-sig").read() if os.path.exists(cesta) else None
    obsah = git(projekt, "show", f"{commit}:data/{jmeno}", binarne=True)
    return None if obsah is None else obsah.decode("utf-8-sig")


def nacti_stav(projekt, commit):
    """Data výzkumného projektu tak, jak byla v daném commitu."""
    s = {}
    for jmeno in SOUBORY:
        text = soubor_v_commitu(projekt, commit, jmeno)
        if jmeno.endswith(".md"):
            s[jmeno[:-3]] = text or ""
        elif jmeno.endswith(".py"):
            ns = {}
            if text:
                exec(compile(text, f"{(commit or 'disk')[:7]}:data/{jmeno}", "exec"), ns)
            s["P"] = ns.get("P", {})
            s["SIDE"] = ns.get("SIDE", [])
            s["LINES"] = ns.get("LINES", {})
        else:
            s[jmeno[:-5]] = json.loads(text) if text else None
    return s


def slug(text):
    t = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", t).strip("-")


def rozdel_jmeno(n):
    """'Josef Novák (1825-1857)' -> ('Josef Novák', '1825-1857', None);
    'Václav Novák (mistr ševcovský, Lipnice 1855)' -> ('Václav Novák', None, 'mistr ševcovský, ...')."""
    m = re.match(r"^(.*?)\s*\((.*)\)\s*$", n)
    if not m:
        return n.strip(), None, None
    jmeno, zavorka = m.group(1).strip(), m.group(2).strip()
    if re.fullmatch(r"[\d\s?*†asipředpo.-]+", zavorka):
        return jmeno, zavorka, None
    return jmeno, None, zavorka


def osoby(stav):
    """Osoby jako slovník id -> data (přímí předci i boční příbuzní)."""
    vysledek = {}
    for n, o in (stav["P"] or {}).items():
        # Pohlaví plyne z čísla (sudé = muž); sex="..." u osoby 1 a tam, kde to appka má jinak (i prázdné = neznámé).
        pohlavi = o["sex"] if "sex" in o else (None if n == 1 else ("M" if n % 2 == 0 else "F"))
        # id = stálé id osoby v appce: "app-..." u osoby přidané v appce (tools/zmeny_z_appky.py), "g-..." a jiná
        # u rodu převzatého z appky (navaz.py). Bez id je to "k<číslo>".
        vysledek[o.get("id") or f"k{n}"] = dict(kekule=n, jmeno=o.get("n", "?"), roky=o.get("y", ""), stav=o.get("st", "unk"),
                                 pohlavi=pohlavi or "", fakta=list(o.get("f", [])), poznamka=o.get("note", ""),
                                 zapisy=list(o.get("r", [])), sourozenci=list(o.get("sib", [])),
                                 **{k: list(o[k]) for k in ("dok", "poradi") if k in o})
    for o in stav["SIDE"] or []:
        # Osoba převzatá z appky (má y nebo f zvlášť) nese jméno přesně, i s „(?)“ u nejistého čtení: nedělí se.
        jmeno, roky, doplnek = (o.get("n", "?").strip(), None, None) if "y" in o or "f" in o else rozdel_jmeno(o.get("n", "?"))
        k = o.get("k")
        oid = o.get("id") or f"s{k}-{slug(jmeno)}"
        while oid in vysledek:
            oid += "-2"
        # Osoba převzatá z appky má roky (y) a fakta (f) zvlášť, ať jdou zpět přesně tak, jak je appka má.
        roky = o.get("y", roky)
        fakta = list(o["f"]) if "f" in o else ([doplnek] if doplnek else [])
        vysledek[oid] = dict(vztah=k, jmeno=jmeno, roky=roky or "", stav=o.get("st", ""), pohlavi=o.get("sex", ""),
                             fakta=fakta, poznamka=o.get("t", ""),
                             zapisy=list(o.get("r", [])),
                             **{k: list(o[v]) for k, v in (("sourozenci", "sib"), ("dok", "dok"), ("poradi", "poradi")) if v in o})
    return vysledek


def odkazy(o, doklady_predka):
    """Zápisy a doklady osoby v pořadí pro appku: r, doklady podle čísla předka (dokumenty.json -> osoby) a doklady
    jmenované u osoby (dok). poradi (u osoby převzaté z appky) drží pořadí, jaké má appka; co v něm není, jde na konec."""
    vsechny = list(dict.fromkeys(o["zapisy"] + doklady_predka.get(o.get("kekule"), []) + o.get("dok", [])))
    poradi = {r: i for i, r in enumerate(o.get("poradi", []))}
    return sorted(vsechny, key=lambda r: poradi.get(r, len(poradi)))


def zaklad_z_appky(appka):
    """Rod převzatý z appky (navaz.py, data/appka.json -> navazano): co appka měla ve chvíli převzetí. Novinka je
    až to, co se od té doby ve výzkumu změnilo, a aktualizace z appky zůstanou."""
    n = (appka or {}).get("navazano") or {}
    return (dict(n.get("pridano") or {}), dict(n.get("zmeneno") or {}), dict(n.get("otisky") or {}),
            list(n.get("aktualizace") or []))


def zapisy(stav):
    prepisy = stav["prepisy"] or {}
    ramecky = stav["zvyrazneni"] or {}
    vysledek = {}
    for z in stav["zaznamy"] or []:
        klic = z.get("klic")
        if not klic:
            continue
        p = prepisy.get(klic) or {}
        vysledek[klic] = dict(z, original=p.get("orig", ""), preklad=p.get("cs", ""),
                              ramecky=(ramecky.get(klic) or {}).get("boxes", []))
    return vysledek


def dokumenty(stav):
    """Rodinné doklady (dokumenty.json) s přepisem a překladem z prepisy.json - klíč je stejný jako u zápisů."""
    prepisy = stav["prepisy"] or {}
    vysledek = {}
    for d in stav["dokumenty"] or []:
        if not d.get("img"):
            continue
        p = prepisy.get(d["img"]) or {}
        vysledek[d["img"]] = dict(d, original=p.get("orig", ""), preklad=p.get("cs", ""))
    return vysledek


def nazev_dokladu(popis):
    """„Rodný a křestní list Františka Komrse, nar. 8. 9. 1864 ...“ -> název a zbytek popisu.
    Dělí se na první čárce nebo tečce mimo závorky."""
    hloubka = 0
    for i, c in enumerate(popis):
        if c == "(":
            hloubka += 1
        elif c == ")" and hloubka:
            hloubka -= 1
        elif hloubka == 0 and c in ",." and popis[i + 1:i + 2] == " " and 0 < i < 110                 and not (c == "." and (popis[i - 1].isdigit() or popis[max(0, i - 3):i].strip().isalpha() and len(popis[:i].split()[-1]) < 4)):
            return popis[:i].strip(), popis[i + 2:].strip()
    return popis.strip().rstrip("."), ""


def zajimavosti(text):
    """data/zajimavosti.md -> [(nadpis, text, podklady)]. Odkazy [jméno](adresa) zůstanou jen jako jméno."""
    text = re.sub(r"<!--.*?-->", "", text or "", flags=re.S)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)

    def odstavec(o):
        # Řádky odstavce se spojí do jednoho, jen odrážky („- “ nebo „* “) zůstanou na svém řádku:
        # appka z nich udělá seznam.
        radky = [r.strip() for r in o.splitlines() if r.strip()]
        return "".join((("\n" if re.match(r"[-*] ", r) else " ") if i else "") + r
                       for i, r in enumerate(radky))

    def odstavce(t):
        return "\n\n".join(odstavec(o) for o in re.split(r"\n\s*\n", t) if o.strip())

    vysledek = []
    for blok in re.split(r"^## ", text, flags=re.M)[1:]:
        nadpis, _, telo = blok.partition("\n")
        telo, _, podklady = telo.partition("*Podklady:*")
        vysledek.append((nadpis.strip(), odstavce(telo), odstavce(podklady)))
    return vysledek


def otisk(data):
    return hashlib.sha1(json.dumps(data, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def historie(projekt):
    """Projde commity, které měnily data/, a určí, kdy co přibylo a kdy se naposledy změnilo."""
    log = git(projekt, "log", "--reverse", "--format=%H%x09%cI%x09%s", "--", "data/")
    if not log:
        return bez_historie(projekt)
    posledni = soubor_v_commitu(projekt, log.splitlines()[-1].split("\t", 1)[0], "appka.json")
    rozdel = lambda d: {tuple(k.split(":", 1)): v for k, v in d.items()}
    pridano, zmeneno, otisky, aktualizace = zaklad_z_appky(json.loads(posledni) if posledni else None)
    pridano, zmeneno, otisky = rozdel(pridano), rozdel(zmeneno), rozdel(otisky)
    posledni_stav = None
    for radek in log.splitlines():
        commit, datum, zprava = radek.split("\t", 2)
        try:
            stav = nacti_stav(projekt, commit)
        except Exception as e:  # rozbitý soubor ve starém commitu nevadí, jen ho přeskočíme
            print(f"  přeskakuji {commit[:7]} ({e})", file=sys.stderr)
            continue
        posledni_stav = stav
        aid = commit[:7]
        zmena = False
        for druh, entity in (("o", osoby(stav)), ("z", zapisy(stav)), ("d", dokumenty(stav))):
            for eid, data in entity.items():
                klic, o = (druh, eid), otisk(data)
                if klic not in otisky:
                    pridano[klic] = aid
                    zmena = True
                elif otisky[klic] != o:
                    zmeneno[klic] = aid
                    zmena = True
                otisky[klic] = o
        if zmena:
            aktualizace.append(dict(id=aid, datum=datum, commit=commit, popis=zprava))
    if posledni_stav is None:
        sys.exit("V historii projektu nejsou žádná data (data/osoby.py).")
    return posledni_stav, pridano, zmeneno, aktualizace


def bez_historie(projekt, zapsat=True):
    """Složka bez gitu (nebo bez commitů): stav z disku jako jedna aktualizace s dnešním datem.
    zapsat=False jen spočítá, paměť vedle výzkumu nezmění (kontrola v navaz.py)."""
    if not os.path.exists(os.path.join(projekt, "data", "osoby.py")):
        sys.exit(f"Ve složce {projekt} není výzkum z nástroje Rodokmen (chybí data/osoby.py).")
    import datetime
    stav = nacti_stav(projekt, None)
    dnes = datetime.datetime.now().astimezone().replace(microsecond=0)
    aid = "d" + dnes.strftime("%y%m%d%H%M")
    # Co už bylo nahráno minule, si pamatuje soubor vedle výzkumu: jinak by se každý den všechno tvářilo jako nové.
    soubor = os.path.join(projekt, ".familysaga-vyzkum.json")
    pamet = dict(zip(("pridano", "zmeneno", "otisky", "aktualizace"), zaklad_z_appky(stav.get("appka"))))
    if os.path.exists(soubor):
        try:
            pamet.update(json.load(open(soubor, encoding="utf-8")))
        except ValueError:
            pass
    zmena = False
    for druh, entity in (("o", osoby(stav)), ("z", zapisy(stav)), ("d", dokumenty(stav))):
        for eid, data in entity.items():
            klic, o = f"{druh}:{eid}", otisk(data)
            if klic not in pamet["otisky"]:
                pamet["pridano"][klic] = aid
                zmena = True
            elif pamet["otisky"][klic] != o:
                pamet["zmeneno"][klic] = aid
                zmena = True
            pamet["otisky"][klic] = o
    if zmena:
        pamet["aktualizace"].append(dict(id=aid, datum=dnes.isoformat(), commit=None,
                                         popis="Nahrání výzkumu" if len(pamet["aktualizace"]) == 0 else "Doplnění výzkumu"))
        if zapsat:
            with open(soubor, "w", encoding="utf-8") as f:
                json.dump(pamet, f, ensure_ascii=False, indent=1)
    rozdel = lambda d: {tuple(k.split(":", 1)): v for k, v in d.items()}
    return stav, rozdel(pamet["pridano"]), rozdel(pamet["zmeneno"]), pamet["aktualizace"]


def el(rodic, jmeno, text=None, **atributy):
    e = ET.SubElement(rodic, jmeno, {k: str(v) for k, v in atributy.items() if v not in (None, "")})
    if text:
        e.text = str(text)
    return e


def zapis_xml(rod_id, stav, pridano, zmeneno, aktualizace, cil, projekt):
    web = stav["web"] or {}
    koren = ET.Element("rodokmen", {"id": rod_id, "verze": "1"})
    el(koren, "nazev", web.get("nazev") or f"Rodokmen {rod_id}")
    el(koren, "popis", web.get("popis") or None)

    e_akt = el(koren, "aktualizace")
    for a in aktualizace:
        el(e_akt, "aktualizace", a["popis"], id=a["id"], datum=a["datum"], commit=a["commit"])

    e_rody = el(koren, "rody")
    for k, (nazev, popis) in sorted((stav["LINES"] or {}).items()):
        el(e_rody, "rod", popis, kekule=k, nazev=nazev)

    # Doklad patří ke každé osobě, o které je (dokumenty.json -> osoby = Kekuleho čísla).
    doklady_osoby = {}
    for did, d in dokumenty(stav).items():
        for k in d.get("osoby", []):
            doklady_osoby.setdefault(k, []).append(did)

    e_osoby = el(koren, "osoby")
    vsechny = osoby(stav)
    poradi = sorted(vsechny, key=lambda i: (0, vsechny[i]["kekule"]) if "kekule" in vsechny[i] else (1, i))
    for oid in poradi:
        o = vsechny[oid]
        e = el(e_osoby, "osoba", id=oid, kekule=o.get("kekule"), vztah=o.get("vztah"), stav=o["stav"],
               pohlavi=o["pohlavi"], pridano=pridano.get(("o", oid)), zmeneno=zmeneno.get(("o", oid)))
        el(e, "jmeno", o["jmeno"])
        el(e, "roky", o["roky"] or None)
        for f in o["fakta"]:
            el(e, "fakt", f)
        # Známí sourozenci jen jako text „Jméno (roky)“: v appce řádek „sourozenci“ v detailu, ne osoby.
        for s in o.get("sourozenci") or []:
            el(e, "sourozenec", s)
        el(e, "poznamka", o["poznamka"] or None)
        for r in odkazy(o, doklady_osoby):
            el(e, "zapis", ref=r)

    obrazky = set()
    e_svazky = el(koren, "svazky")
    for sid, s in sorted((stav["svazky"] or {}).items()):
        el(e_svazky, "svazek", id=sid, archiv=s.get("archiv"), nazev=s.get("svazek"), popis=s.get("popis"), url=s.get("url"))

    e_zapisy = el(koren, "zapisy")
    def obrazek_zapisu(klic, z):
        # Výřez je vyrezy/<klíč>.jpg; soubor = jiné jméno (obrázek převzatý z appky).
        jmeno = z.get("soubor") or f"{klic}.jpg"
        if not os.path.exists(os.path.join(projekt, "vyrezy", jmeno)):
            return None
        obrazky.add(jmeno)
        return jmeno

    for klic, z in zapisy(stav).items():
        obrazek = obrazek_zapisu(klic, z)
        e = el(e_zapisy, "zapis", klic=klic, druh=z.get("druh", "J"), datum=z.get("datum"), svazek=z.get("svazek"),
               snimek=z.get("snimek"), odkaz=z.get("odkaz"), obrazek=obrazek,
               pridano=pridano.get(("z", klic)), zmeneno=zmeneno.get(("z", klic)))
        el(e, "nazev", z.get("nazev") or klic)
        if z.get("popis"):  # podtitul zápisu převzatého z appky
            el(e, "popis", z["popis"])
        el(e, "shrnuti", z.get("shrnuti") or None)
        el(e, "original", z["original"] or None)
        el(e, "preklad", z["preklad"] or None)
        for b in z["ramecky"]:
            if len(b) == 4:
                el(e, "ramecek", x0=b[0], y0=b[1], x1=b[2], y1=b[3])

    # Rodinné doklady jsou zápisy druhu D: stejná karta, přepis i zvýraznění novinek jako u matrik.
    for did, d in dokumenty(stav).items():
        obrazek = obrazek_zapisu(did, d)
        if "nazev" in d:
            # Doklad převzatý z appky (navaz.py) nese údaje zvlášť, ať jdou zpět přesně: název, podtitul, shrnutí,
            # datum, odkaz; přepis a překlad jsou v prepisy.json jako u zápisů.
            e = el(e_zapisy, "zapis", klic=did, druh="D", datum=d.get("datum"), svazek=d.get("svazek"),
                   snimek=d.get("snimek"), odkaz=d.get("odkaz"), obrazek=obrazek,
                   pridano=pridano.get(("d", did)), zmeneno=zmeneno.get(("d", did)))
            el(e, "nazev", d["nazev"] or did)
            if d.get("podtitul"):
                el(e, "popis", d["podtitul"])
            el(e, "shrnuti", d.get("shrnuti") or None)
            el(e, "original", d["original"] or None)
            el(e, "preklad", d["preklad"] or None)
            continue
        nazev, zbytek = nazev_dokladu(d.get("popis", "") or did)
        e = el(e_zapisy, "zapis", klic=did, druh="D", obrazek=obrazek,
               pridano=pridano.get(("d", did)), zmeneno=zmeneno.get(("d", did)))
        el(e, "nazev", nazev)
        el(e, "popis", zbytek or None)
        el(e, "shrnuti", d["preklad"] or None)
        el(e, "original", d["original"] or None)

    # Zajímavosti (data/zajimavosti.md); k osobám je přiřadí appka podle jmen v textu.
    e_zaj = el(koren, "zajimavosti")
    for nadpis, text, podklady in zajimavosti(stav.get("zajimavosti")):
        e = el(e_zaj, "zajimavost")
        el(e, "nazev", nadpis)
        el(e, "text", text or None)
        el(e, "podklady", podklady or None)

    e_mista = el(koren, "mista")
    for nazev, m in sorted((stav["mista"] or {}).items()):
        if "lat" in m and "lon" in m:
            el(e_mista, "misto", nazev=nazev, lat=m["lat"], lon=m["lon"], re=m.get("re"))
    # Dohledané domy a kostely (data/stavby.json): na kartě osoby tlačítko na mapu. Bez lat/lon = schovaná poloha.
    if stav["stavby"]:
        e_stavby = el(koren, "stavby")
        for nazev, s in stav["stavby"].items():
            el(e_stavby, "stavba", s.get("popis"), nazev=nazev, druh=s.get("druh") or "jine",
               lat=s.get("lat"), lon=s.get("lon"), re=s.get("re"))

    ET.indent(koren, space="  ")
    os.makedirs(cil, exist_ok=True)
    cesta = os.path.join(cil, "rodokmen.xml")
    obsah = '<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(koren, encoding="unicode") + "\n"
    stary = open(cesta, encoding="utf-8").read() if os.path.exists(cesta) else None
    if stary != obsah:
        with open(cesta, "w", encoding="utf-8", newline="\n") as f:
            f.write(obsah)
    return cesta, obrazky, stary != obsah


def zkopiruj_obrazky(projekt, obrazky, cil):
    slozka = os.path.join(cil, "obrazky")
    os.makedirs(slozka, exist_ok=True)
    nove = 0
    for jmeno in sorted(obrazky):
        zdroj, kam = os.path.join(projekt, "vyrezy", jmeno), os.path.join(slozka, jmeno)
        if not os.path.exists(kam) or os.path.getsize(kam) != os.path.getsize(zdroj) \
                or open(kam, "rb").read() != open(zdroj, "rb").read():
            shutil.copyfile(zdroj, kam)
            nove += 1
    smazane = 0
    for jmeno in os.listdir(slozka):
        if jmeno not in obrazky:
            os.remove(os.path.join(slozka, jmeno))
            smazane += 1
    return nove, smazane


def nastaveni_nahravani(url, klic):
    """Adresa appky a klíč: parametr > proměnná prostředí > ~/.familysaga.json."""
    soubor = os.path.join(os.path.expanduser("~"), ".familysaga.json")
    ulozene = {}
    if os.path.exists(soubor):
        try:
            ulozene = json.load(open(soubor, encoding="utf-8"))
        except ValueError as ex:
            sys.exit(f"{soubor} není platný JSON: {ex}")
    url = url or os.environ.get("FAMILYSAGA_URL") or ulozene.get("url") or "https://familysaga.eu"
    klic = klic or os.environ.get("FAMILYSAGA_KLIC") or ulozene.get("klic")
    return url.rstrip("/"), klic


def nahraj(slozka, rod_id, url, klic, popis, zdroj):
    """Zabalí slozka (rodokmen.xml + obrazky/) do ZIP a pošle appce. Vrací True, když appka balík přijala."""
    balik = os.path.join(slozka, "..", f"{rod_id}.zip")
    with zipfile.ZipFile(balik, "w") as z:
        z.write(os.path.join(slozka, "rodokmen.xml"), "rodokmen.xml", compress_type=zipfile.ZIP_DEFLATED)
        z.writestr("nahrani.json", json.dumps({"format": "familysaga", "verze": 1, "popis": popis, "zdroj": zdroj},
                                              ensure_ascii=False), compress_type=zipfile.ZIP_DEFLATED)
        obrazky = os.path.join(slozka, "obrazky")
        for jmeno in sorted(os.listdir(obrazky)) if os.path.isdir(obrazky) else []:
            z.write(os.path.join(obrazky, jmeno), f"obrazky/{jmeno}", compress_type=zipfile.ZIP_STORED)
    velikost = os.path.getsize(balik)
    adresa = f"{url}/api/rody/{rod_id}/nahrani"
    with open(balik, "rb") as data:
        pozadavek = urllib.request.Request(adresa, data=data, method="POST", headers={
            "Authorization": f"Bearer {klic}", "Content-Type": "application/zip", "Content-Length": str(velikost),
            "User-Agent": "familysaga-prevod"})
        try:
            with urllib.request.urlopen(pozadavek, timeout=300) as odpoved:
                vysledek, ok = json.loads(odpoved.read().decode("utf-8")), True
        except urllib.error.HTTPError as ex:
            telo = ex.read().decode("utf-8", errors="replace")
            try:
                vysledek = json.loads(telo)
            except ValueError:
                vysledek = {"chyby": [f"HTTP {ex.code}: {telo[:300]}"]}
            ok = False
        except (urllib.error.URLError, OSError) as ex:
            print(f"  Appka na {url} neodpovídá ({getattr(ex, 'reason', ex)}). Běží? Data se pošlou příště, stav se neztratí.")
            return False
    if ok and vysledek.get("bezeZmeny"):
        print(f"  Appka {url} už tahle data má (dávka {vysledek['davka']}), nic se nezměnilo.")
    elif ok:
        z = vysledek.get("zmeny") or {}
        print(f"  Nahráno do {url}: dávka {vysledek['davka']}, {vysledek['osob']} osob, {vysledek['zapisu']} zápisů,"
              f" {vysledek['obrazku']} obrázků ({velikost / 1024 / 1024:.1f} MB).")
        if z:
            print(f"    změny: osoby +{z['noveOsoby']} ~{z['zmeneneOsoby']} -{z['odebraneOsoby']},"
                  f" zápisy +{z['noveZapisy']} ~{z['zmeneneZapisy']} -{z['odebraneZapisy']}, nové obrázky {z['noveObrazky']}")
        strety = vysledek.get("strety") or []
        if strety:
            print(f"    STŘETY ({len(strety)}): tyhle údaje mezitím někdo upravil v appce jinak, nepřepsaly se"
                  " a čekají na rozhodnutí správce (v appce záložka Změny):")
            for s in strety[:20]:
                print(f"      {s['cil']} {s['klic']}, {s['pole']}: v appce {s['appka']}, ve výzkumu {s['zdroj']}")
            if len(strety) > 20:
                print(f"      ... a dalších {len(strety) - 20}")
        chybi = vysledek.get("chybi") or {}
        # Erby obcí doplňuje komunita (uživatel): obec bez erbu se musí říct, jinak skončí tichem (docs/chybi-v-appce.md).
        obce = chybi.get("obceBezErbu") or []
        if obce:
            print(f"    ERBY, k těmhle obcím appka nemá znak ({len(obce)}): "
                  + ", ".join(o["obec"] + (" (návrh čeká na schválení)" if o.get("navrh") else "") for o in obce)
                  + ". Úřední znak obce jde přidat: familysaga.py erb (osada bez vlastního znaku má znak obce, ke které patří).")
        povolani = chybi.get("povolaniBezIkony") or []
        if povolani:
            print(f"    IKONY, povolání bez ikony ({len(povolani)}, nahlášeno autorům appky): "
                  + ", ".join(f"{p['povolani']} ({p['osob']})" for p in povolani[:15]) + (" a další" if len(povolani) > 15 else ""))
        varianty, pribehy = chybi.get("maloVariantKreseb") or [], chybi.get("pribehyBezKresby") or []
        if varianty:
            print("    KRESBY, hodily by se další varianty: "
                  + ", ".join(f"{v['tema']} +{v['hodilyBySe']} (opakuje se u {v['osob']} osob)" for v in varianty))
        if pribehy:
            print(f"    KRESBY, příběhy bez kresby na míru ({len(pribehy)}): "
                  + ", ".join(f"„{p['nazev']}“" for p in pribehy[:15]) + (" a další" if len(pribehy) > 15 else ""))
    else:
        print(f"  Appka balík ODMÍTLA ({adresa}):")
        for c in vysledek.get("chyby", []):
            print(f"    chyba: {c}")
    for u in vysledek.get("upozorneni", []):
        print(f"    upozornění: {u}")
    return ok


def stav_v_appce(projekt, url, klic, rod_id):
    """Má appka poslední stav výzkumu? Vrací (True/False/None, popis); None = nejde zjistit.
    Zdroj každého nahrání nese „stav <commit>“ (commit výzkumu, ze kterého se nahrávalo). Když se od něj
    nezměnil žádný nahrávaný soubor (data/<SOUBORY>, vyrezy/), appka je aktuální."""
    if not klic:
        return None, "chybí klíč (Nastavení rodokmenu, Nahrávání z výzkumu)"
    pozadavek = urllib.request.Request(f"{url}/api/rody/{rod_id}/davky", headers={"Authorization": f"Bearer {klic}"})
    try:
        with urllib.request.urlopen(pozadavek, timeout=30) as odpoved:
            davky = json.loads(odpoved.read().decode("utf-8"))
    except urllib.error.HTTPError as ex:
        return None, f"appka odpověděla {ex.code}: {ex.read().decode('utf-8', errors='replace')[:200]}"
    except (urllib.error.URLError, OSError) as ex:
        return None, f"appka na {url} neodpovídá ({getattr(ex, 'reason', ex)})"
    head = (git(projekt, "rev-parse", "HEAD") or "").strip()
    if not head:
        return None, "složka výzkumu nemá uložené změny (git)"
    for d in sorted(davky, key=lambda d: d.get("cas") or "", reverse=True):
        m = re.search(r"stav ([0-9a-f]{40})", d.get("zdroj") or "")
        if not m or git(projekt, "cat-file", "-e", m.group(1) + "^{commit}") is None:
            continue
        rozdil = git(projekt, "diff", "--name-only", m.group(1), head, "--", *[f"data/{s}" for s in SOUBORY], "vyrezy/")
        if rozdil is None:
            continue
        if not rozdil.split():
            return True, "appka má všechno, co je ve výzkumu uložené"
        datum = (git(projekt, "log", "-1", "--format=%cI", m.group(1)) or "").strip()[:10]
        return False, f"od posledního nahrání ({datum}) přibyly ve výzkumu změny, které appka ještě nemá"
    return False, "z tohoto výzkumu appka zatím nemá žádné nahrání"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("projekt", nargs="?", default=".", help="složka výzkumu (obsahuje data/osoby.py)")
    ap.add_argument("--rod", required=True, help="označení rodokmenu z adresy appky (familysaga.eu/rod/<označení>)")
    ap.add_argument("--ano", action="store_true", help="opravdu nahrát (uživatel to potvrdil)")
    ap.add_argument("--stav", action="store_true",
                    help="jen zjistit, jestli appka má poslední uložený stav výzkumu (nic neposílá); kód 0 = má, 1 = nemá, 2 = nejde zjistit")
    ap.add_argument("--jen-kdyz-chybi", action="store_true",
                    help="s --ano: nahrát, jen když appka nemá poslední uložený stav výzkumu")
    ap.add_argument("--url", help="adresa appky (jinak FAMILYSAGA_URL, ~/.familysaga.json, https://familysaga.eu)")
    a = ap.parse_args()
    if a.jen_kdyz_chybi and not a.ano:
        ap.error("--jen-kdyz-chybi patří k --ano (bez --ano se nic neposílá)")

    projekt = os.path.abspath(a.projekt)
    rod_id = slug(a.rod)
    url, klic = nastaveni_nahravani(a.url, None)
    if a.stav:
        ma, popis = stav_v_appce(projekt, url, klic, rod_id)
        print(("APPKA JE AKTUÁLNÍ: " if ma else "APPKA JE POZADU: " if ma is False else "NEJDE ZJISTIT: ") + popis + ".")
        if ma is False:
            print("Nabídni uživateli nahrání (vyzkum.py bez --stav ukáže co, s --ano po souhlasu nahraje).")
        sys.exit(0 if ma else 1 if ma is False else 2)
    if a.jen_kdyz_chybi:
        ma, popis = stav_v_appce(projekt, url, klic, rod_id)
        if ma is None:
            print(f"POZOR: appka nejspíš NEMÁ poslední data výzkumu, {popis}. Až půjde, pusť tenhle příkaz znovu.")
            sys.exit(2)
        if ma:
            print(f"Appka je aktuální: {popis}.")
            return
        print(f"Appka je pozadu: {popis}. Nahrávám.")
    docasna = tempfile.mkdtemp(prefix="familysaga-")
    cil = os.path.join(docasna, rod_id)
    try:
        stav, pridano, zmeneno, aktualizace = historie(projekt)
        _, obrazky, _ = zapis_xml(rod_id, stav, pridano, zmeneno, aktualizace, cil, projekt)
        zkopiruj_obrazky(projekt, obrazky, cil)

        lide = osoby(stav)
        predku = sum(1 for o in lide.values() if "kekule" in o)
        generaci = max((o["kekule"].bit_length() for o in lide.values() if "kekule" in o), default=0)
        bez_vyrezu = len(zapisy(stav)) + len(dokumenty(stav)) - len(obrazky)
        print(f"Výzkum ve složce {projekt}:")
        print(f"  {predku} předků v {generaci} generacích, {len(lide) - predku} dalších příbuzných,")
        print(f"  {len(zapisy(stav))} zápisů z matrik, {len(dokumenty(stav))} rodinných dokladů, {len(obrazky)} obrázků,"
              f" {len(zajimavosti(stav.get('zajimavosti')))} příběhů a zajímavostí, {len(aktualizace)} uložených změn v historii.")
        if bez_vyrezu > 0:
            print(f"  Upozornění: {bez_vyrezu} zápisů nemá výřez ve složce vyrezy/, nahrají se bez obrázku.")
        posledni = aktualizace[-1] if aktualizace else None
        if posledni and posledni["commit"]:
            print(f"  Poslední uložená změna {posledni['datum'][:10]}: {posledni['popis']}")
            if git(projekt, "status", "--porcelain", "--", "data/"):
                print("  POZOR: ve složce data/ jsou změny, které nástroj Rodokmen ještě neuložil (commit)."
                      " Ty se nenahrají. Nejdřív je ulož.")
        print("  O žijících osobách appka uloží jen jméno, rok narození a povolání.")

        if not a.ano:
            print(f"Zatím jsem nic neposlal. Cíl: {url}/rod/{rod_id}. Až to uživatel potvrdí, spusť znovu s --ano.")
            return
        if not klic:
            sys.exit("Chybí klíč. V appce: Nastavení rodokmenu, Nahrávání z výzkumu, vytvořit klíč. Appka ukáže obsah"
                     " souboru .familysaga.json: uložte ho do své domovské složky.")
        popis = posledni["popis"] if posledni else None
        zdroj = f"vyzkum.py, výzkum {posledni['id']}" if posledni else "vyzkum.py"
        # Commit výzkumu, ze kterého se nahrává: podle něj --stav pozná, že appka je aktuální.
        if head := (git(projekt, "rev-parse", "HEAD") or "").strip():
            zdroj += f", stav {head}"
        if not nahraj(cil, rod_id, url, klic, popis, zdroj):
            sys.exit(1)
    finally:
        shutil.rmtree(docasna, ignore_errors=True)


if __name__ == "__main__":
    main()
