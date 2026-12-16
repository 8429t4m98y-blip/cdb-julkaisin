#!/usr/bin/env python3
"""
Julkaisin — DIY-ajastin Instagramiin. Monitili: kuvat ja reelit.

Lukee jono.json:n, julkaisee jokaisen postauksen jonka aika on jo mennyt ja
joka on tilassa "odottaa", ja merkitsee sen julkaistuksi. Pyörii GitHub
Actionsissa cron-ajastimella (ks. .github/workflows/julkaise.yml).

Jonorivi valitsee tilin kentällä "tili" (oletus "cdb") ja median joko
kentällä "kuva" (repon polku -> raw.githubusercontent) tai "video"
("<release-tagi>/<tiedosto.mp4>" -> Release-liite). Video menee ulos
reelinä: media_type=REELS + video_url.

Kenttä "kuvat" (lista, 2–10 kohdetta) tekee karusellin: jokainen kohde on joko
kuva (repon polku) tai video (".mp4", muoto "<release-tagi>/<tiedosto.mp4>").
Kohteista luodaan lapsikontit, ja ne kootaan emokontiksi media_type=CAROUSEL.
Kenttä "kuvat" ei saa olla samalla rivillä kuin "kuva", "video" tai "video_url".

Kenttä "story" (vain videorivit) julkaisee reelin perään storyn samalla ajolla:
true = sama video, "<release-tagi>/<tiedosto.mp4>" tai URL = erillinen story-
versio (Metan raja 3–60 s). Rajapinta ei jaa reeliä storyyn, vaan story on oma
videonsa ilman tekstiä ja tarroja [mitattu 2026-10-20]. Storyn virhe ei koske
reeliin: se kirjataan kenttiin story_virhe / story_yrityksia ja yritetään
seuraavissa ajoissa uudelleen.

Token luetaan ympäristömuuttujasta IG_TOKEN (GitHub Secret); paikallisessa
ajossa fallback ../../../tools/instagram-api/.env (LONG_TOKEN). Tili-ID:t ovat
allowlistissa alla — ne eivät ole salaisuuksia, vain token on.

Meta hakee median itse annetusta osoitteesta, joten repon on oltava julkinen
ja osoitteen toimittava ilman kirjautumista. Tämä on eri latauspolku kuin
Instagram API/ig_publish_reel.py:n rupload — ja se on syy tämän olemassaoloon:
rupload kaatuu yli ~60 s klipeillä, video_url ei [mitattu 2026-08-19].

Kuiva-ajo: `python3 julkaise.py --kuiva` lukee jonon ja tiliä (GET), mutta ei
julkaise, ei luo kontteja eikä kirjoita jono.json:ia; tulostaa rivit `KUIVA: …`.
Ilman lippua käytös on entinen.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

BASE = "https://graph.facebook.com/v25.0"
# @miikameierilla ei ole Facebook-sivua, ja sen reelit kaatuivat FB-tokenilla 5/5
# virheeseen 2207085 (28.10.–15.12.2026). Video menee siksi Instagram-kirjautumisen
# omalla tokenilla ja osoitteella. Kuvat ja karusellit toimivat FB-tokenilla kuten ennen.
IG_BASE = "https://graph.instagram.com/v25.0"
IG_LOGIN_TILIT = ("miikameier",)
HERE = os.path.dirname(os.path.abspath(__file__))
KUIVA = "--kuiva" in sys.argv[1:]   # S4: ei sivuvaikutuksia, vain `KUIVA:`-rivit
JONO_PATH = os.path.join(HERE, "jono.json")

# Uudelleenyritys saman ajon sisällä (Metan container-kilpajuoksu).
JULKAISU_YRITYKSET = 4
JULKAISU_ODOTUS = 15          # sekuntia yritysten välissä
# Montako cron-ajoa saa yrittää samaa postausta ennen kuin se jää virheeseen.
MAX_AJOYRITYKSET = 3
# Yksittäisen HTTP-kutsun aikakatkaisu. Ilman tätä jumittunut yhteys roikkuu
# GitHubin ajorajaan asti (6 h) eikä jonon tila päädy koskaan levylle.
HTTP_TIMEOUT = 60

# Kontin valmistumisen pollaus: kuva on heti valmis, video transkoodataan.
POLLAUS = {"kuva": (10, 3), "video": (40, 15)}   # (kierrosta, sekuntia välissä)

# Karusellin kohteiden määrä (Metan raja: 2–10).
KARUSELLI_MIN, KARUSELLI_MAX = 2, 10

# Tili-allowlist. IG Business Account -ID:t EIVÄT ole salaisuuksia (sama lista
# on Instagram API/ig_publish_reel.py:n turvaportissa) — vain token on. Lista
# on tässä siksi, ettei uusi tili vaadi käyntiä GitHubin secret-näkymässä.
# Ympäristömuuttuja IG_ID_<AVAIN> ohittaa rivin; vanha IG_ID = @coaches.database.
TILIT = {
    "cdb":        "17841437462011709",   # @coaches.database
    "monologi":   "17841435019135389",   # @monologi.podcast
    "miikameier": "17841400232383202",   # @miikameier
    "teamera":    "17841441289626947",   # @teamera.coaching
    "fta":        "17841472678652316",   # @finnishtrainingacademy
}
OLETUSTILI = "cdb"


# --------------------------------------------------------------------------- #
# Konfiguraatio
# --------------------------------------------------------------------------- #
def load_config():
    """Token + tili-ID:t + median julkiset perusosoitteet."""
    token = os.environ.get("IG_TOKEN")

    # Paikallinen fallback: keskitetty Instagram API -kansion .env
    if not token:
        env_path = os.path.join(HERE, "..", "..", "..", "tools", "instagram-api", ".env")
        if os.path.exists(env_path):
            with open(env_path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("LONG_TOKEN="):
                        token = line.partition("=")[2].strip()
    if not token:
        sys.exit("✗ IG_TOKEN puuttuu (env / Instagram API/.env LONG_TOKEN).")

    # Tili-ID:t: allowlist + ympäristön ohitukset. IG_ID = vanha yhden tilin secret.
    tilit = dict(TILIT)
    if os.environ.get("IG_ID"):
        tilit[OLETUSTILI] = os.environ["IG_ID"]
    for avain in list(tilit):
        oma = os.environ.get(f"IG_ID_{avain.upper()}")
        if oma:
            tilit[avain] = oma

    # Median julkiset perusosoitteet. Actionsissa rakennetaan automaattisesti.
    repo = os.environ.get("GITHUB_REPOSITORY")       # "owner/repo"
    ref = os.environ.get("GITHUB_REF_NAME", "main")  # branch
    raw_base = os.environ.get("RAW_BASE")
    if not raw_base and repo:
        raw_base = f"https://raw.githubusercontent.com/{repo}/{ref}"
    release_base = os.environ.get("RELEASE_BASE")
    if not release_base and repo:
        release_base = f"https://github.com/{repo}/releases/download"

    return token, tilit, raw_base, release_base


def valitse_tili(item, tilit):
    """Jonorivin tili -> IG-ID. Tuntematon tili pysäyttää tämän rivin."""
    avain = (item.get("tili") or OLETUSTILI).strip().lower()
    if avain not in tilit:
        raise RuntimeError(
            f"tuntematon tili {avain!r} — sallitut: {', '.join(sorted(tilit))}"
        )
    return avain, tilit[avain]


def karuselli_kohteet(item, raw_base, release_base):
    """Rivin "kuvat"-lista -> [(laji, julkinen URL), ...]. Validoi ennen verkkoa.

    Kohde jonka pääte on .mp4 on video ("<tagi>/<tiedosto.mp4>", sama muoto ja
    sama Release-osoite kuin "video"-kentässä), kaikki muu on kuva (repon polku).
    """
    for kentta in ("kuva", "video", "video_url"):
        if item.get(kentta):
            raise RuntimeError(
                f"rivillä on sekä 'kuvat' että '{kentta}' — karuselli käyttää vain 'kuvat'-kenttää"
            )
    kuvat = item["kuvat"]
    if not isinstance(kuvat, list):
        raise RuntimeError("'kuvat' on oltava lista repopolkuja")
    if not KARUSELLI_MIN <= len(kuvat) <= KARUSELLI_MAX:
        raise RuntimeError(
            f"karusellissa on oltava {KARUSELLI_MIN}–{KARUSELLI_MAX} kohdetta, rivillä on {len(kuvat)}"
        )
    kohteet = []
    for nro, polku in enumerate(kuvat, start=1):
        if not isinstance(polku, str) or not polku.strip():
            raise RuntimeError(f"'kuvat'-kohde {nro} ei ole polku (tyhjä tai ei merkkijono)")
        polku = polku.strip()
        try:
            if polku.lower().endswith(".mp4"):
                kohteet.append(media_osoite({"video": polku}, raw_base, release_base))
            else:
                kohteet.append(media_osoite({"kuva": polku}, raw_base, release_base))
        except RuntimeError as e:
            raise RuntimeError(f"'kuvat'-kohde {nro} ({polku}): {e}")
    return kohteet


def media_osoite(item, raw_base, release_base):
    """Jonorivi -> (laji, julkinen URL). laji on "kuva" tai "video".

    Karusellirivillä ("kuvat") palautuu ("karuselli", [(laji, URL), ...]).
    """
    if item.get("kuvat") is not None:
        return "karuselli", karuselli_kohteet(item, raw_base, release_base)
    if item.get("video_url"):                       # valmis osoite sellaisenaan
        return "video", item["video_url"]
    if item.get("video"):                           # "<tagi>/<tiedosto.mp4>"
        if not release_base:
            raise RuntimeError("RELEASE_BASE / GITHUB_REPOSITORY puuttuu")
        tagi, _, nimi = item["video"].partition("/")
        if not nimi:
            raise RuntimeError(
                f"video-kentän muoto on '<release-tagi>/<tiedosto.mp4>', sai {item['video']!r}"
            )
        return "video", f"{release_base}/{urllib.parse.quote(tagi)}/{urllib.parse.quote(nimi)}"
    if item.get("kuva"):
        if not raw_base:
            raise RuntimeError("RAW_BASE / GITHUB_REPOSITORY puuttuu")
        return "kuva", f"{raw_base}/{urllib.parse.quote(item['kuva'])}"
    raise RuntimeError("rivillä ei ole kenttää kuva, video eikä video_url")


def story_osoite(item, laji, url, release_base):
    """Rivin "story"-kenttä -> storyn videon URL tai None. Validoi ennen verkkoa.

    true = sama video kuin reelillä · "<tagi>/<tiedosto.mp4>" = Release-liite ·
    "https://…" = valmis osoite. Story tehdään vain videoriville.
    """
    story = item.get("story")
    if not story:
        return None
    if laji != "video":
        raise RuntimeError("'story' vaatii videorivin (video tai video_url) — kuvasta tai karusellista ei tehdä storya")
    if story is True:
        return url
    if isinstance(story, str) and story.strip():
        story = story.strip()
        if story.startswith(("http://", "https://")):
            return story
        try:
            return media_osoite({"video": story}, None, release_base)[1]
        except RuntimeError as e:
            raise RuntimeError(f"'story': {e}")
    raise RuntimeError("'story' on true tai '<release-tagi>/<tiedosto.mp4>'")


# --------------------------------------------------------------------------- #
# Graph API -apurit
# --------------------------------------------------------------------------- #
def tallenna(jono):
    """Kirjoita jonon tila levylle HETI, joka rivin muutoksen jälkeen.

    Ennen 2026-08-20 tila kirjoitettiin vasta koko silmukan jälkeen. Jos ajo
    kuoli kesken (GitHubin infra tappoi kolme ajoa 08-06), levyllä luki yhä
    "odottaa" rivistä joka oli jo Instagramissa → seuraava ajo julkaisi sen
    uudelleen, eikä jo_julkaistu-tuplasuoja lauennut (se ajettiin vain
    virhe-riveille). Videolla yksi rivi kestää jopa ~11 min, joten ikkuna oli
    aito, ei teoreettinen.
    """
    if KUIVA:
        print("KUIVA: kirjoittaisi jono.json:n")
        return
    with open(JONO_PATH, "w", encoding="utf-8") as f:
        json.dump(jono, f, ensure_ascii=False, indent=2)
        f.write("\n")


def login_token():
    return (os.environ.get("IG_LOGIN_TOKEN") or "").strip()


def osoite(params):
    """Kutsun osoite tokenin mukaan: Instagram-kirjautumisen token toimii vain IG_BASEssa."""
    lt = login_token()
    return IG_BASE if lt and params.get("access_token") == lt else BASE


def rivin_token(tili, laji, token):
    """Rivin token. Ilman IG_LOGIN_TOKENia kaikki toimii kuten ennen."""
    if tili in IG_LOGIN_TILIT and laji == "video" and login_token():
        return login_token()
    return token


def api_post(path, params):
    if KUIVA:   # takaportti: kaikki Graph API -kirjoitukset kulkevat tästä
        print(f"KUIVA: POST {osoite(params)}/{path} (ei lähetetty)")
        return {"id": "KUIVA"}
    data = urllib.parse.urlencode(params).encode()
    req = urllib.request.Request(f"{osoite(params)}/{path}", data=data, method="POST")
    with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as r:
        return json.loads(r.read())


def api_get(path, params):
    q = urllib.parse.urlencode(params)
    with urllib.request.urlopen(f"{osoite(params)}/{path}?{q}", timeout=HTTP_TIMEOUT) as r:
        return json.loads(r.read())


def on_ohimeneva(body):
    """Kannattaako sama julkaisuyritys toistaa hetken päästä?

    Metan container voi raportoida status_code=FINISHED hetkeä ennen kuin se on
    oikeasti julkaisukelpoinen; media_publish vastaa silloin 9007 / 2207027
    ("Media ID is not available"). Odottaminen korjaa sen. Todettu 2026-07-23,
    kun vt-11 kaatui juuri tähän.
    """
    try:
        virhe = json.loads(body).get("error", {})
    except ValueError:
        return False
    if virhe.get("is_transient"):
        return True
    return virhe.get("code") == 9007 or virhe.get("error_subcode") == 2207027


def jo_julkaistu(ig_id, token, caption):
    """Onko sama caption jo tilillä? Palauttaa media_id:n tai None.

    Ajetaan JOKAISELLE erääntyneelle riville ennen julkaisua. Syy: rivin tila voi
    hävitä ilman että riville jää jälkeä siitä (ks. main). Kustannus on yksi GET
    per erääntynyt rivi. Jos kysely epäonnistuu, palautetaan None — tarkistuksen
    puute ei saa estää julkaisua, koska julkaisematta jäänyt postaus on tässä
    suunnassa halvempi virhe kuin julkaisun estäminen.
    """
    try:
        res = api_get(f"{ig_id}/media", {
            "fields": "id,caption",
            "limit": "25",
            "access_token": token,
        })
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
        return None
    for media in res.get("data", []):
        if (media.get("caption") or "").strip() == caption.strip():
            return media.get("id")
    return None


def story_jo_julkaistu(ig_id, token, aika):
    """Onko tilillä jo story, joka julkaistiin rivin ajastetun ajan jälkeen?
    Palauttaa media_id:n tai None.

    Storyssa ei ole kuvatekstiä, joten jo_julkaistu ei tunnista sitä. Ajetaan
    vain kun rivin tila on voinut hävitä (reel löytyi jo tililtä tai story on
    uusinnassa) — ei tuoreelle julkaisulle, jottei saman ajon aiempi story
    näyttäisi myöhemmän rivin storylta. Kyselyn virhe → None, kuten jo_julkaistu.
    """
    try:
        res = api_get(f"{ig_id}/stories", {
            "fields": "id,timestamp",
            "access_token": token,
        })
    except (urllib.error.HTTPError, urllib.error.URLError, ValueError):
        return None
    for media in res.get("data", []):
        try:
            ts = datetime.strptime(media.get("timestamp", ""), "%Y-%m-%dT%H:%M:%S%z")
        except ValueError:
            continue
        if ts >= aika:
            return media.get("id")
    return None


def collab_param(item):
    """Valinnainen collab-kutsu parametreiksi — ks. luo_collab_kontti."""
    if not item.get("collab"):
        return {}
    collab = item["collab"]
    return {"collaborators": json.dumps(collab if isinstance(collab, list) else [collab])}


def luo_collab_kontti(ig_id, params, item):
    """POST {ig_id}/media, collab-kutsun kanssa jos rivillä on "collab".

    Vastaanottaja hyväksyy tai hylkää kutsun IG:ssä. Toimi yritys- ja
    sisällöntuottajatileille (miikameier, mikkefriman); henkilökohtaiselle
    tilille mittaamaton (Utti, 19.10.). Jos Meta hylkää kontin collabin kanssa,
    kontti luodaan uudelleen ilman sitä ⇒ postaus lähtee silti ajallaan, ja
    riville jää "collab_pudotettu": true. Kontin luonti ei julkaise mitään,
    joten uusi yritys on turvallinen.
    """
    collab = collab_param(item)
    if collab:
        try:
            return api_post(f"{ig_id}/media", {**params, **collab})["id"]
        except urllib.error.HTTPError as e:
            if item.get("collab_pakko"):
                raise   # sovittu yhteisjulkaisu: ei koskaan ulos ilman collabia (Miika 16.12.)
            print(f"  … collab-kutsu hylättiin ({e.code}: {e.read().decode(errors='replace')[:300]}), luodaan kontti ilman collabia")
    cid = api_post(f"{ig_id}/media", params)["id"]
    if collab:
        item["collab_pudotettu"] = True
    return cid


def luo_kontti(ig_id, token, laji, url, item):
    """Luo media-container. Video menee reelinä; Meta hakee tiedoston itse."""
    params = {"caption": item["caption"], "access_token": token}
    if laji == "video":
        params["media_type"] = "REELS"
        params["video_url"] = url
    else:
        params["image_url"] = url
    # Reelin kansikuva, valinnainen: täysi URL kenttään "kansi_url".
    # Jos Meta hylkää kannen, kontti luodaan uudelleen ilman sitä ⇒ reel lähtee
    # silti ajallaan, kansi on silloin Metan oletusruutu. Collab: luo_collab_kontti.
    if laji == "video" and item.get("kansi_url"):
        try:
            return luo_collab_kontti(ig_id, {**params, "cover_url": item["kansi_url"]}, item)
        except urllib.error.HTTPError as e:
            print(f"  … kansikuva hylättiin ({e.code}), luodaan kontti ilman kantta")
    return luo_collab_kontti(ig_id, params, item)


def odota_valmista(creation_id, token, laji):
    """Odota että container on valmis. Kuva on käytännössä heti, video
    transkoodataan (mitattu 08-19: 73 s reel ~45 s).

    True  = valmis julkaistavaksi.
    False = kontti on kuollut (ERROR tai kadonnut, esim. Metan 24 h vanhenemisen
            jälkeen) → soittaja luo uuden. Aikakatkaisu sen sijaan nostaa
            poikkeuksen: kontti voi yhä valmistua, joten se pollataan uusinnassa
            loppuun eikä transkoodata alusta.
    """
    kierrokset, odotus = POLLAUS[laji]
    for _ in range(kierrokset):
        try:
            status = api_get(f"{creation_id}", {
                "fields": "status_code,status",
                "access_token": token,
            })
        except urllib.error.HTTPError:
            return False
        code = status.get("status_code")
        if code == "FINISHED":
            return True
        if code == "ERROR":
            print(f"  … kontti {creation_id} on ERROR: {status.get('status', '')}")
            return False
        time.sleep(odotus)
    raise RuntimeError(f"Container ei valmistunut ajoissa (creation_id={creation_id})")


def julkaise_media(ig_id, token, laji, url, item, merkitse):
    """Kaksivaiheinen julkaisu: luo container → odota valmista → media_publish.
    Palauttaa julkaistun median ID:n.

    `merkitse(creation_id)` tallentaa kontin riville levylle heti kun se on
    olemassa. Sen ansiosta kesken kuollut ajo tunnistetaan seuraavalla kerralla,
    ja uusinta jatkaa vanhaa konttia sen sijaan että transkoodaisi videon alusta.
    """
    creation_id = item.get("creation_id")
    if creation_id:
        print(f"  … jatketaan aiemmin luotua konttia {creation_id}")
        if not odota_valmista(creation_id, token, laji):
            print("  … vanha kontti ei kelpaa, luodaan uusi")
            creation_id = None
            merkitse(None)
    if not creation_id:
        creation_id = luo_kontti(ig_id, token, laji, url, item)
        merkitse(creation_id)
        if not odota_valmista(creation_id, token, laji):
            raise RuntimeError(f"Container ERROR (creation_id={creation_id})")

    return julkaise_kontti(ig_id, token, creation_id)


def julkaise_kontti(ig_id, token, creation_id):
    """media_publish valmiille kontille. Ohimenevä "ei vielä valmis" → odota ja
    yritä uudelleen. Palauttaa julkaistun median ID:n."""
    for yritys in range(1, JULKAISU_YRITYKSET + 1):
        try:
            pub = api_post(f"{ig_id}/media_publish", {
                "creation_id": creation_id,
                "access_token": token,
            })
            return pub["id"]
        except urllib.error.HTTPError as e:
            body = e.read().decode()
            if not on_ohimeneva(body) or yritys == JULKAISU_YRITYKSET:
                raise RuntimeError(body)
            print(f"  … ei vielä julkaisukelpoinen (yritys {yritys}/{JULKAISU_YRITYKSET}), odotetaan {JULKAISU_ODOTUS} s")
            time.sleep(JULKAISU_ODOTUS)


def julkaise_story(ig_id, token, url, item, merkitse_story):
    """Story: kontti media_type=STORIES → odota FINISHED → media_publish.
    Uusinta jatkaa riville tallennettua story_creation_id:tä kuten reel."""
    creation_id = item.get("story_creation_id")
    if creation_id and not odota_valmista(creation_id, token, "video"):
        print("  … vanha story-kontti ei kelpaa, luodaan uusi")
        creation_id = None
        merkitse_story(None)
    if not creation_id:
        creation_id = api_post(f"{ig_id}/media", {
            "media_type": "STORIES",
            "video_url": url,
            "access_token": token,
        })["id"]
        merkitse_story(creation_id)
        if not odota_valmista(creation_id, token, "video"):
            raise RuntimeError(f"Story-kontti ERROR (creation_id={creation_id})")
    return julkaise_kontti(ig_id, token, creation_id)


def hoida_story(ig_id, token, url, item, jono, aika, tarkista_tili):
    """Julkaise rivin story ja kirjaa tulos riville. True = ok, False = virhe.

    Reel on tässä vaiheessa jo ulkona: storyn virhe ei muuta rivin tilaa eikä
    julkaise reeliä uudelleen, vaan jää kenttiin story_virhe / story_yrityksia.
    """
    def valmis(media_id):
        item["story_media_id"] = media_id
        for kentta in ("story_virhe", "story_yrityksia", "story_creation_id"):
            item.pop(kentta, None)
        tallenna(jono)

    if KUIVA:
        print(f"KUIVA: julkaisisi storyn riville {item.get('id')}")
        return True

    if tarkista_tili:
        vanha = story_jo_julkaistu(ig_id, token, aika)
        if vanha:
            print(f"  → story oli jo tilillä (media_id={vanha}) — ei julkaista uudelleen.")
            valmis(vanha)
            return True

    def merkitse_story(cid):
        if cid:
            item["story_creation_id"] = cid
        else:
            item.pop("story_creation_id", None)
        tallenna(jono)

    try:
        media_id = julkaise_story(ig_id, token, url, item, merkitse_story)
    except (urllib.error.HTTPError, RuntimeError, KeyError) as e:
        msg = e.read().decode() if isinstance(e, urllib.error.HTTPError) else str(e)
        item["story_virhe"] = msg
        item["story_yrityksia"] = item.get("story_yrityksia", 0) + 1
        tallenna(jono)
        print(f"  ✗ STORYN VIRHE (reel on ulkona): {msg}")
        return False
    valmis(media_id)
    print(f"  ✓ story julkaistu, media_id={media_id}")
    return True


def luo_lapsi(ig_id, token, laji, url):
    """Karusellin lapsikontti: ei omaa kuvatekstiä, vain is_carousel_item."""
    params = {"is_carousel_item": "true", "access_token": token}
    if laji == "video":
        params["media_type"] = "VIDEO"
        params["video_url"] = url
    else:
        params["image_url"] = url
    return api_post(f"{ig_id}/media", params)["id"]


def julkaise_karuselli(ig_id, token, kohteet, item, merkitse, merkitse_lapset):
    """Karuselli: lapsikontit → odota FINISHED → emokontti CAROUSEL → odota →
    media_publish. Palauttaa julkaistun median ID:n.

    `merkitse(creation_id)` tallentaa emokontin ja `merkitse_lapset(idt)`
    lapsikontit riville heti kun ne ovat olemassa (ks. tallenna()). Uusinta
    jatkaa niistä: valmiita lapsia ei luoda uudestaan, ja videolapset
    transkoodataan vain kerran. Vain kuollut (ERROR / kadonnut) lapsi luodaan
    uudelleen. Emokontin ERROR hylkää myös lapset.
    """
    # Karusellin odotus mitoitetaan hitaimman kohteen mukaan.
    emon_laji = "video" if any(laji == "video" for laji, _ in kohteet) else "kuva"

    creation_id = item.get("creation_id")
    lapset = [c for c in (item.get("lapsi_idt") or []) if c][:len(kohteet)]
    if creation_id:
        print(f"  … jatketaan aiemmin luotua karusellikonttia {creation_id}")
        if not odota_valmista(creation_id, token, emon_laji):
            print("  … vanha karusellikontti ei kelpaa, luodaan uusi")
            creation_id = None
            lapset = []
            merkitse(None)
            merkitse_lapset(lapset)

    if not creation_id:
        # Lapsikontit: luo puuttuvat, tarkista olemassa olevat.
        for nro, (laji, url) in enumerate(kohteet):
            if nro < len(lapset) and odota_valmista(lapset[nro], token, laji):
                continue
            if nro < len(lapset):
                print(f"  … lapsikontti {nro + 1}/{len(kohteet)} ei kelpaa, luodaan uusi")
                lapset[nro] = luo_lapsi(ig_id, token, laji, url)
            else:
                lapset.append(luo_lapsi(ig_id, token, laji, url))
            merkitse_lapset(lapset)
            if not odota_valmista(lapset[nro], token, laji):
                raise RuntimeError(f"Lapsikontti {nro + 1} ERROR (creation_id={lapset[nro]})")

        params = {
            "media_type": "CAROUSEL",
            "children": ",".join(lapset),
            "caption": item["caption"],
            "access_token": token,
        }
        creation_id = luo_collab_kontti(ig_id, params, item)
        merkitse(creation_id)
        if not odota_valmista(creation_id, token, emon_laji):
            raise RuntimeError(f"Karusellikontti ERROR (creation_id={creation_id})")

    return julkaise_kontti(ig_id, token, creation_id)


# --------------------------------------------------------------------------- #
# Päälogiikka
# --------------------------------------------------------------------------- #
def main():
    token, tilit, raw_base, release_base = load_config()

    with open(JONO_PATH, encoding="utf-8") as f:
        jono = json.load(f)

    nyt = datetime.now(timezone.utc)
    julkaistu = 0
    virheita = 0

    for item in jono:
        tila = item.get("tila")
        uusinta = tila == "virhe" and item.get("ajoyrityksia", 1) < MAX_AJOYRITYKSET
        # Reel on ulkona, mutta story puuttuu (virhe tai ajo kuoli välissä).
        story_kesken = (tila == "julkaistu" and item.get("story")
                        and not item.get("story_media_id")
                        and item.get("story_yrityksia", 0) < MAX_AJOYRITYKSET)
        if tila != "odottaa" and not uusinta and not story_kesken:
            continue
        aika_str = item.get("aika")
        if not aika_str:
            continue
        try:
            aika = datetime.fromisoformat(aika_str)
            if aika.tzinfo is None:
                aika = aika.replace(tzinfo=timezone.utc)
        except ValueError:
            print(f"  ⚠ {item.get('id')}: virheellinen aika '{aika_str}' — ohitetaan")
            continue
        if aika > nyt:
            continue  # ei vielä erääntynyt

        if story_kesken:
            # Vain story: rivin tila pysyy "julkaistu" tapahtui mitä tahansa.
            try:
                tili, ig_id = valitse_tili(item, tilit)
                laji, url = media_osoite(item, raw_base, release_base)
                rtoken = rivin_token(tili, laji, token)
                story_url = story_osoite(item, laji, url, release_base)
            except RuntimeError as e:
                item["story_virhe"] = str(e)
                item["story_yrityksia"] = MAX_AJOYRITYKSET
                virheita += 1
                tallenna(jono)
                print(f"  ✗ {item.get('id')} (story): {e}")
                continue
            print(f"→ {item['id']}: story puuttuu, yritys {item.get('story_yrityksia', 0) + 1}/{MAX_AJOYRITYKSET} → @{tili}")
            if not hoida_story(ig_id, rtoken, story_url, item, jono, aika, tarkista_tili=True):
                virheita += 1
            continue

        # Tili, kuvateksti ja median osoite ratkaistaan ennen kuin mitään
        # lähetetään. Rikkinäinen rivi ei saa kaataa koko ajoa muiden alta —
        # ja kuvateksti tarkistetaan tässä, koska jo_julkaistu vertaa sitä.
        try:
            tili, ig_id = valitse_tili(item, tilit)
            laji, url = media_osoite(item, raw_base, release_base)
            rtoken = rivin_token(tili, laji, token)
            story_url = story_osoite(item, laji, url, release_base)
            if not (item.get("caption") or "").strip():
                raise RuntimeError("rivillä ei ole kuvatekstiä (caption)")
        except RuntimeError as e:
            item["tila"] = "virhe"
            item["virhe"] = str(e)
            item["ajoyrityksia"] = item.get("ajoyrityksia", 0) + 1
            virheita += 1
            tallenna(jono)
            print(f"  ✗ {item.get('id')}: {e}")
            continue

        # Meniköhän se sittenkin ulos? Tuplapostaus on pahempi kuin julkaisematta
        # jäänyt postaus, ja rivin tila voi hävitä ilman että riville jää siitä
        # mitään jälkeä: Actionsissa levy on väliaikainen, ja ainoa pysyvä
        # kirjoitus on ajon lopun commit. Jos runner kuolee kesken (3/500 ajoa,
        # kaikki 08-06) tai commitin push hylätään (main liikkui ajon aikana),
        # levylle kirjoitettu "julkaistu" ei päädy mihinkään ja rivi palaa
        # seuraavaan ajoon tilassa "odottaa" ILMAN creation_id:tä — eli ilman
        # yhtäkään merkkiä siitä että se on jo Instagramissa.
        # ⇒ Tarkistus ajetaan JOKAISELLE erääntyneelle riville, ei vain
        # uusinnoille ja kesken jääneille. Hinta: yksi GET per erääntynyt rivi.
        vanha = jo_julkaistu(ig_id, rtoken, item["caption"])
        if vanha:
            print(f"→ {item['id']} oli jo tilillä (media_id={vanha}) — merkitään julkaistuksi, ei julkaista uudelleen.")
            item["tila"] = "julkaistu"
            item["media_id"] = vanha
            item["julkaistu_aika"] = nyt.isoformat()
            item.pop("virhe", None)
            item.pop("ajoyrityksia", None)
            item.pop("creation_id", None)
            item.pop("lapsi_idt", None)
            tallenna(jono)
            if story_url and not item.get("story_media_id"):
                if not hoida_story(ig_id, rtoken, story_url, item, jono, aika, tarkista_tili=True):
                    virheita += 1
            continue
        if uusinta:
            print(f"→ {item['id']}: uusintayritys {item.get('ajoyrityksia', 1) + 1}/{MAX_AJOYRITYKSET}")

        def merkitse(cid, _item=item):
            """Kontti riville ja levylle heti — ks. tallenna()."""
            if cid:
                _item["creation_id"] = cid
            else:
                _item.pop("creation_id", None)
            tallenna(jono)

        def merkitse_lapset(idt, _item=item):
            """Karusellin lapsikontit riville ja levylle heti."""
            if idt:
                _item["lapsi_idt"] = list(idt)
            else:
                _item.pop("lapsi_idt", None)
            tallenna(jono)

        if KUIVA:
            print(f"KUIVA: julkaisisi {item['id']} → @{tili} ({laji})")
            if story_url:
                hoida_story(ig_id, rtoken, story_url, item, jono, aika, tarkista_tili=False)
            continue
        print(f"→ Julkaistaan {item['id']} → @{tili} ({laji}) …")
        try:
            if laji == "karuselli":
                media_id = julkaise_karuselli(ig_id, rtoken, url, item, merkitse, merkitse_lapset)
            else:
                media_id = julkaise_media(ig_id, rtoken, laji, url, item, merkitse)
            item["tila"] = "julkaistu"
            item["media_id"] = media_id
            item["julkaistu_aika"] = nyt.isoformat()
            item.pop("virhe", None)
            item.pop("ajoyrityksia", None)
            item.pop("creation_id", None)
            item.pop("lapsi_idt", None)
            tallenna(jono)
            julkaistu += 1
            print(f"  ✓ julkaistu, media_id={media_id}")
        except (urllib.error.HTTPError, RuntimeError, KeyError) as e:
            msg = e.read().decode() if isinstance(e, urllib.error.HTTPError) else str(e)
            item["tila"] = "virhe"
            item["virhe"] = msg
            item["ajoyrityksia"] = item.get("ajoyrityksia", 0) + 1
            virheita += 1
            if "2207085" in msg:
                item.pop("creation_id", None)   # sama kontti kaatui 3/3: uusinta tekee uuden
            tallenna(jono)   # creation_id jää riville: uusinta jatkaa samaa konttia
            jaljella = MAX_AJOYRITYKSET - item["ajoyrityksia"]
            print(f"  ✗ VIRHE: {msg}")
            print(f"    ({'yritetään seuraavassa ajossa uudelleen, ' + str(jaljella) + ' yritystä jäljellä' if jaljella > 0 else 'yritykset käytetty — jää virheeseen, vaatii käsin korjauksen'})")
        else:
            # Story vasta kun reel on ulkona ja tila levyllä (try:n ulkopuolella),
            # jotta storyn virhe ei koskaan johda reelin uusintaan.
            if story_url and not hoida_story(ig_id, rtoken, story_url, item, jono, aika, tarkista_tili=False):
                virheita += 1

    tallenna(jono)   # varmistus; tila on kirjoitettu jo joka rivin jälkeen

    print(f"\nValmis. Julkaistu: {julkaistu}, virheitä: {virheita}.")
    if virheita:
        sys.exit(1)  # → GitHub lähettää sähköpostin epäonnistuneesta ajosta


if __name__ == "__main__":
    main()
