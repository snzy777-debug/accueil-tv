"""Relais de l'accueil TV : rassemble les sorties en direct et les garde en cache.

Sources officielles, sans clé :
  - Top 10 Netflix Belgique (netflix.com/tudum/top10)
  - flux RSS YouTube des chaînes officielles (bandes-annonces) et des créateurs (vidéos)
  - flux iTunes d'Apple : top titres et top clips en Belgique, avec extraits
  - Open-Meteo : météo et heures du soleil
  - Twitch (images publiques et decapi.me) : qui est en direct
  - ESPN : matchs des équipes suivies
Lancer : python relais.py [port]
"""
import gzip, html, http.client, io, json, os, re, ssl, sys, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import certifi
    SSL = ssl.create_default_context(cafile=certifi.where())  # liste de certificats à jour, celle de Windows peut être périmée
except ImportError:
    SSL = ssl.create_default_context()

ICI = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(ICI, 'cache')
FICHIER = os.path.join(CACHE, 'accueil.json')
MEMO = os.path.join(CACHE, 'memo.json')
LIENS = os.path.join(CACHE, 'extraits.json')
os.makedirs(CACHE, exist_ok=True)
FRAIS = 30 * 60  # secondes avant de rafraîchir

SERVICES = {'netflix': 'UCroNr00O68n25IqSNapMK8w', 'disney': 'UCfrLPVjIxAJzNFu_TsevXVw', 'prime': 'UC4YtyYW5RpGBgQqChMyjfIg'}
NOMS = {'netflix': 'Netflix', 'disney': 'Disney+', 'prime': 'Prime Video'}
CHAINES = {
    'UCWeg2Pkate69NFdBeuRFTAw': 'Squeezie', 'UCL9aTJb0ur4sovxcppAopEw': 'Inoxtag', 'UCgvqvBoSHB1ctlyyhoHrGwQ': 'Amixem',
    'UCo3i0nUzZjjLuM7VjAVz4zA': 'Michou', 'UC-rxbkEj6SkT4v2lniSBsVA': 'Fortnite FR',
}
CINE = {'UCZ0o1IeuSSceEixZbSATWtw': 'Warner Bros.', 'UCpg68SNgngFLjpqiXDItU0w': 'Universal', 'UCakQLdwrxuo0KhJ49Sq2csA': 'Disney', 'UCWeGmNiIrrqcDYdLh9sjVDg': 'Marvel'}
DESSINS = {'UCO-sJY43ksC5ir_Jf1YJDew': 'Cartoon Network', 'UCeGvSi1Tb8OV78ue3_tux1A': 'Nickelodeon', 'UCf2L21tpe1P-Y4QjOXkCIvQ': 'Crunchyroll'}
VILLES = {'Bruxelles': (50.85, 4.35), 'Liège': (50.63, 5.57), 'Charleroi': (50.41, 4.44), 'Namur': (50.47, 4.87), 'Mons': (50.45, 3.95), 'Anvers': (51.22, 4.40)}
MOIS = 'janvier février mars avril mai juin juillet août septembre octobre novembre décembre'.split()

verrou = threading.Lock()
en_cours = threading.Lock()


def lire(url, delai=15):
    r = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0', 'Accept-Encoding': 'gzip', 'Accept-Language': 'fr-BE,fr;q=0.9'})
    with urllib.request.urlopen(r, timeout=delai, context=SSL) as f:
        b = f.read()
        return gzip.decompress(b) if f.headers.get('Content-Encoding') == 'gzip' else b


def lire_netflix(chemin, saut=0):
    # Netflix tronque la page si on annonce « Connection: close » : il faut garder la connexion ouverte
    c = http.client.HTTPSConnection('www.netflix.com', timeout=20, context=SSL)
    try:
        c.request('GET', chemin, headers={'User-Agent': 'Mozilla/5.0', 'Accept': 'text/html', 'Accept-Encoding': 'gzip', 'Accept-Language': 'fr-BE,fr;q=0.9', 'Connection': 'keep-alive'})
        r = c.getresponse()
        b = r.read()
        if r.status in (301, 302, 307, 308) and saut < 3:
            return lire_netflix(urllib.parse.urlsplit(r.headers['Location'])._replace(scheme='', netloc='').geturl(), saut + 1)
        if r.status != 200:
            raise ValueError('Netflix répond %d' % r.status)
        return (gzip.decompress(b) if r.headers.get('Content-Encoding') == 'gzip' else b).decode('utf-8', 'replace')
    finally:
        c.close()


def charger(p, defaut):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return defaut


def ecrire(p, d):
    with verrou:
        t = p + '.tmp'
        with open(t, 'w', encoding='utf-8') as f:
            json.dump(d, f, ensure_ascii=False)
        os.replace(t, p)


memo = charger(MEMO, {})


def souvenir(cle, calcul):
    """Résultat gardé pour toujours (images et fiches ne changent pas)."""
    if cle not in memo:
        try:
            memo[cle] = calcul()
        except Exception as e:
            print('  échec', cle, repr(e)[:90])
            return None
    return memo[cle]


def cle(t):
    t = unicodedata.normalize('NFKD', t.lower())
    return re.sub(r'[^a-z0-9]', '', ''.join(c for c in t if not unicodedata.combining(c)))


def jour(iso):
    d = datetime.fromisoformat(iso.replace('Z', '+00:00'))
    return '%d%s %s' % (d.day, 'er' if d.day == 1 else '', MOIS[d.month - 1])


# ---------- Images : bandes noires et couleur dominante ----------
def ouvrir(url):
    return Image.open(io.BytesIO(lire(url, 10))).convert('RGB')


def couleur(im):
    """Couleur la plus présente parmi les teintes vives, assombrie si elle est trop claire."""
    o = im.resize((48, 27)).tobytes()
    seaux = {}
    for r, g, b in zip(o[0::3], o[1::3], o[2::3]):
        mx, mn = max(r, g, b), min(r, g, b)
        if mx < 45 or mx - mn < 28:
            continue
        k = (r // 40, g // 40, b // 40)
        s = seaux.setdefault(k, [0, 0, 0, 0])
        p = (mx - mn) / 255.0
        s[0] += r * p; s[1] += g * p; s[2] += b * p; s[3] += p
    if not seaux:
        return '#3a4152'
    r, g, b, p = max(seaux.values(), key=lambda s: s[3])
    return '#%02x%02x%02x' % (int(r / p), int(g / p), int(b / p))


def bandes(im):
    """Part de l'image occupée par une bande noire en haut ou à gauche (0 à 0.2)."""
    return max(bande(im), bande(im.transpose(Image.Transpose.TRANSPOSE)))


def bande(im):
    w, h = im.size
    px = im.load()
    n = 0
    for y in range(int(h * .2)):
        if max(max(px[x, y]) for x in range(0, w, 4)) > 26:
            break
        n += 1
    return n / h


def analyse_yt(v):
    ims = []
    for n in (1, 2, 3):
        try:
            ims.append(ouvrir('https://i.ytimg.com/vi/%s/mq%d.jpg' % (v, n)))
        except Exception:
            pass
    if not ims:
        raise ValueError('pas d’image')
    b = min(bandes(i) for i in ims)
    hd = True
    try:
        lire('https://i.ytimg.com/vi/%s/maxres2.jpg' % v, 10)
    except Exception:
        hd = False
    return {'z': round(1 / (1 - 2 * b) + (.02 if b > .01 else 0), 3), 'c': couleur(ims[1 if len(ims) > 1 else 0]), 'hd': hd}


# ---------- Flux YouTube ----------
NS = {'a': 'http://www.w3.org/2005/Atom', 'yt': 'http://www.youtube.com/xml/schemas/2015', 'm': 'http://search.yahoo.com/mrss/'}


def flux(uc, x=None):
    # la liste UULF ne contient que les vraies vidéos, sans les Shorts
    if x is None:
        x = ET.fromstring(lire('https://www.youtube.com/feeds/videos.xml?playlist_id=UULF' + uc[2:]))
    out = []
    for e in x.findall('a:entry', NS):
        s = e.find('.//m:statistics', NS)
        out.append({'v': e.findtext('yt:videoId', '', NS), 't': e.findtext('a:title', '', NS), 'd': e.findtext('a:published', '', NS),
                    'o': e.findtext('.//m:description', '', NS) or '', 'n': int(s.get('views')) if s is not None else 0})
    return out


def utile(t):
    """Description sans les liens ni les textes de présentation de la chaîne."""
    return re.split(r'https?://|►|#|\bAbonnez|\bRegarder sur|\bRegardez sur|\bÀ propos de|\bRendez-vous', t)[0]


def resume(t):
    t = utile(t)
    t = ''.join(c for c in t if unicodedata.category(c) not in ('So', 'Cs', 'Sk', 'Cf') and c != '\ufe0f')
    t = re.sub(r'\s+', ' ', t).strip()
    if len(t) > 190:
        c = t[:190]
        f = max(c.rfind('. '), c.rfind('! '), c.rfind('? '))
        t = c[:f + 1] if f > 60 else c[:c.rfind(' ')] + '…'
    return t


ANIM = re.compile(r'anim[ée]|animation|dessin|manga|anime\b|bizarre adventure|pixar|simpson', re.I)
SERIE = re.compile(r's[ée]rie|saison|[ée]pisode', re.I)
FILM = re.compile(r'\bfilm\b|long[- ]m[ée]trage|cin[ée]ma', re.I)


def bandes_annonces(app, uc=None):
    out, vus = [], {}
    for e in flux(uc or SERVICES[app]):
        if not re.search(r'bande[- ]annonce|teaser|premi[èe]res images', e['t'], re.I) or re.search(r'\bNFL\b|WWE|gameday', e['t'], re.I):
            continue
        t = re.split(r'\s*[-–|]\s*(?:nouvelle\s+|nouveau\s+)?(?:bande[- ]annonce|teaser|premi[èe]res images)', e['t'], flags=re.I)[0]
        t = re.split(r'\s*\|\s*', t)[0].strip()
        sous = ''
        m = re.search(r'\s*[-–,]?\s*((?:la derni[èe]re )?saison(?:\s\d+)?|\d+e [ée]tape)\s*$', t, re.I)
        if m:
            sous = m[1][0].upper() + m[1][1:]
            t = t[:m.start()].strip()
        t = re.sub(r'\s+:', ' :', t)
        t = re.sub(r'\b(?!voilà|déjà|delà|holà)(\w{3,})à(?= l)', r'\1 à', t, flags=re.I)  # espace oublié dans le titre d'origine
        k = cle(t)
        vo = bool(re.search(r'VOST|\bVO\b', e['t']))
        if k in vus:  # même titre : on préfère la VF
            if vus[k]['vo'] and not vo:
                vus[k].update(yt=e['v'], vo=False)
            continue
        texte = e['t'] + ' ' + utile(e['o'])
        if uc and not re.search(r'cin[ée]ma', texte, re.I):  # les studios publient aussi des jeux et des documentaires
            continue
        ms, mf = SERIE.search(texte), FILM.search(texte)
        genre = 'film' if uc else 'serie' if sous or (ms and not (mf and mf.start() < ms.start())) else 'film'
        sur = bool(sous or ms or mf)
        it = {'id': 'ba-' + e['v'], 'k': genre, 'anim': bool(ANIM.search(texte)), 'app': app, 't': t, 'sur': sur or bool(uc), 'yt': e['v'], 'vo': vo, 'date': e['d'], 'o': resume(e['o']),
              'infos': [x for x in (sous, ('Série' if genre == 'serie' else 'Film') if sur and not sous else '', 'Bande-annonce du ' + jour(e['d'])) if x]}
        it['sortie'] = date_sortie(texte, e['d'])
        lien = re.search(r'netflix\.com/(?:[\w-]+/)?title/(\d+)', e['o'])  # titre exact, pour ouvrir Netflix dessus
        if app == 'netflix' and lien:
            it['lien'] = int(lien[1])
        vus[k] = it
        out.append(it)
    return out


DATE = re.compile(r'\b(\d{1,2})(?:er)?\s+(janvier|f[ée]vrier|mars|avril|mai|juin|juillet|ao[ûu]t|septembre|octobre|novembre|d[ée]cembre)\b(?:\s+(20\d\d))?', re.I)


def date_sortie(texte, publie):
    """Première date annoncée dans le texte de la bande-annonce, à partir du jour de publication."""
    p = datetime.fromisoformat(publie.replace('Z', '+00:00')).date()
    for m in DATE.finditer(texte):
        mois = [cle(x) for x in MOIS].index(cle(m[2])) + 1
        for an in [int(m[3])] if m[3] else [p.year, p.year + 1]:
            try:
                d = p.replace(year=an, month=mois, day=int(m[1]))
            except ValueError:
                continue
            if d >= p:
                return d.isoformat()
    return None


def cinema():
    def un(c):
        try:
            return [dict(x, id='ci-' + x['yt'], infos=['Au cinéma', CINE[c], x['infos'][-1]]) for x in bandes_annonces('youtube', c)[:6]]
        except Exception as e:
            print('  chaîne', CINE[c], repr(e)[:80])
            return []
    with ThreadPoolExecutor(4) as p:
        l = [x for r in p.map(un, CINE) for x in r]
    return sorted(l, key=lambda x: x['date'], reverse=True)[:12]


def dessins():
    def un(c):
        out = []
        for e in flux(c)[:6]:
            t = re.split(r'\s*[|\]]\s*', e['t'])[0]
            t = re.sub(r'\s+', ' ', ''.join(x for x in t if unicodedata.category(x) not in ('So', 'Cs', 'Sk', 'Cf') and x != '\ufe0f')).strip()
            if len(t) > 3:
                out.append({'id': 'da-' + e['v'], 'k': 'video', 'anim': True, 'app': 'youtube', 't': t, 'yt': e['v'], 'chaine': DESSINS[c], 'vues': e['n'], 'date': e['d'], 'infos': [], 'o': resume(e['o'])})
        return out[:5]
    with ThreadPoolExecutor(3) as p:
        l = sorted((x for r in p.map(un, DESSINS) for x in r), key=lambda x: x['date'], reverse=True)
    with ThreadPoolExecutor(8) as p:
        list(p.map(habiller_yt, l))
    return l


def habiller_yt(it):
    a = souvenir('yt4-' + it['yt'], lambda: analyse_yt(it['yt'])) or {'z': 1, 'c': '#3a4152', 'hd': False}
    base = 'https://i.ytimg.com/vi/%s/' % it['yt']
    if it['k'] == 'video':
        it['img'] = base + 'mqdefault.jpg'
        it['fond'] = [base + 'maxresdefault.jpg'] + ([base + 'maxres%d.jpg' % n for n in (1, 2, 3)] if a['hd'] else [])
    else:
        it['img'] = base + 'mq2.jpg'
        it['fond'] = [base + ('maxres%d.jpg' if a['hd'] else 'hq%d.jpg') % n for n in (2, 1, 3)]
    it['z'], it['c'] = a['z'], a['c']
    it.pop('vo', None)


# ---------- Netflix Top 10 Belgique ----------
def dejs(s):
    def r(m):
        x = m[1]
        if x[0] in 'xu' and len(x) > 1:
            return chr(int(x[1:], 16))
        return {'n': '\n', 't': '\t', 'r': '\r', 'b': '\b', 'f': '\f'}.get(x, x)
    return re.sub(r'\\(x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|.)', r, s, flags=re.S)


extraits = {int(k): v for k, v in charger(LIENS, {}).items()}  # bandes-annonces Netflix : liens valables quelques heures


def fiche_netflix(n):
    h = lire_netflix('/be-fr/title/%d' % n)
    m = re.search(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', h, re.S)
    d = json.loads(m[1])
    v = re.search(r'"contentUrl":"(https://[^"]+?\.mp4[^"]*)"', m[1])
    if v:
        u = v[1].replace('\\u0026', '&').replace('&amp;', '&')
        e = re.search(r'[?&]e=(\d+)', u)
        extraits[n] = (u, int(e[1]) if e else time.time() + 3600)
    g = d.get('genre') or ''
    return {'t': html.unescape(d.get('name') or ''), 'o': html.unescape(d.get('description') or ''), 'g': html.unescape(g if isinstance(g, str) else ', '.join(g))}


def top_netflix(suffixe, genre):
    h = lire_netflix('/tudum/top10/belgium' + suffixe)
    i = h.index('PulseTop10ItemEntity:')
    s = dejs(h[h.index('>', h.rfind('<script', 0, i)) + 1:h.index('</script>', i)])
    lus = {}
    for m in re.finditer(r'"PulseTop10ItemEntity:[^"]+":\{', s):
        x, _ = json.JSONDecoder().raw_decode(s[m.end() - 1:])
        lus.setdefault(x['top10']['weeklyRank'], x)

    def art(x, nom):
        for k, v in ((x.get('artwork') or {}).get(nom) or {}).items():
            if k.startswith('urlsSized') and v:
                return v[0]
        return {}

    def un(rang):
        x = lus[rang]
        v, n = x['top10Video'], x['top10']['videoId']
        f = souvenir('nf3-%d' % n, lambda: fiche_netflix(n)) or {}
        titre = f.get('t') or ((v.get('parentShow') or {}).get('title') if v.get('parentShow') else None) or v['title']
        s_ = v.get('number')
        meme = cle(titre) == cle((v.get('parentShow') or {}).get('title') or v['title'])  # le logo fourni est en version anglaise
        g = art(x, 'storyArt')
        if not g:
            return None
        infos = ['N° %d en Belgique' % rang, f.get('g') or ('Série' if genre == 'serie' else 'Film')]
        if genre == 'serie' and s_:
            infos.insert(1, 'Saison %s' % s_)
        elif v.get('releaseYear'):
            infos.append(str(v['releaseYear']))
        return {'id': 'nf-%d' % n, 'k': genre, 'anim': bool(ANIM.search(f.get('g') or '')), 'app': 'netflix', 'nf': n, 'lien': n, 'rang': rang, 't': titre, 'o': f.get('o') or v.get('shortSynopsis') or '',
                'infos': infos, 'age': (v.get('maturityRating') or '') + ('+' if (v.get('maturityRating') or '').isdigit() else ''),
                'img': g['url'], 'fond': [g['url']], 'logo': art(x, 'logoArt').get('url') if meme else None, 'z': 1,
                'foc': [round((g.get('focalPoint') or {}).get(a, .5) * 100) for a in 'xy'],
                'c': souvenir('co-%d' % n, lambda: couleur(ouvrir(g['url']))) or '#3a4152'}
    with ThreadPoolExecutor(5) as p:
        return [r for r in p.map(un, sorted(lus)) if r]


# ---------- YouTube (créateurs) ----------
def videos(chaines):
    def un(c):
        try:
            return [dict(e, c=c) for e in flux(c)[:4]]
        except Exception as x:
            print('  chaîne', chaines[c], repr(x)[:80])
            return []
    with ThreadPoolExecutor(8) as p:
        tout = [e for l in p.map(un, chaines) for e in l]
    tout.sort(key=lambda e: e['d'], reverse=True)
    out = []
    for e in tout[:20]:
        it = {'id': 'yt-' + e['v'], 'k': 'video', 'app': 'youtube', 't': e['t'], 'yt': e['v'], 'chaine': chaines[e['c']], 'vues': e['n'], 'date': e['d'], 'infos': [], 'o': ''}
        out.append(it)
    with ThreadPoolExecutor(8) as p:
        list(p.map(habiller_yt, out))
    return out


# ---------- Musique ----------
def musique():
    def flux_it(nom):
        return json.loads(lire('https://itunes.apple.com/be/rss/%s/limit=20/json' % nom))['feed']['entry']

    def pochette(e, n):
        return re.sub(r'/\d+x\d+[a-z]*\.\w+$', '/%dx%dbb.jpg' % (n, n), e['im:image'][-1]['label'])

    def extrait(e):
        for l in e['link']:
            if l['attributes'].get('type', '').startswith(('audio', 'video')):
                return l['attributes']['href']

    def un(a):
        genre, i, e = a
        n = e['id']['attributes']['im:id']
        img = pochette(e, 300)
        t = re.sub(r'\s*\((single version|remaster[^)]*|official[^)]*)\)', '', e['im:name']['label'], flags=re.I)
        it = {'id': genre + '-' + n, 'k': genre, 'app': 'spotify', 't': t, 'artiste': e['im:artist']['label'], 'rang': i + 1, 'o': '',
              'infos': ['N° %d en Belgique' % (i + 1), e['im:artist']['label']],
              'date': (e.get('im:releaseDate') or {}).get('label', ''), 'img': img, 'fond': [pochette(e, 600)], 'z': 1,
              'c': souvenir('mu-' + n, lambda: couleur(ouvrir(img))) or '#3a4152'}
        it['mp4' if genre == 'clip' else 'audio'] = extrait(e)
        return it
    with ThreadPoolExecutor(10) as p:
        s, c = p.submit(flux_it, 'topsongs'), p.submit(flux_it, 'topmusicvideos')
        s, c = s.result(), c.result()
        return list(p.map(un, [('titre', i, e) for i, e in enumerate(s)])), [x for x in p.map(un, [('clip', i, e) for i, e in enumerate(c)]) if x.get('mp4')]


# ---------- Assemblage ----------
def construire(chaines):
    t0 = time.time()
    ancien = charger(FICHIER, {})
    avant = ancien.get('blocs', {})
    taches = {'nf_films': lambda: top_netflix('', 'film'), 'nf_series': lambda: top_netflix('/tv', 'serie'), 'musique': musique, 'videos': lambda: videos(chaines), 'cine': cinema, 'dessins': dessins}
    for a in SERVICES:
        taches['ba_' + a] = lambda a=a: bandes_annonces(a)
    blocs, erreurs = {}, []
    with ThreadPoolExecutor(len(taches)) as p:
        f = {n: p.submit(x) for n, x in taches.items()}
        for n in f:
            try:
                blocs[n] = f[n].result()
                if not blocs[n]:
                    raise ValueError('vide')
            except Exception as e:  # source en panne : on garde la dernière version connue
                erreurs.append(n)
                print('  source', n, repr(e)[:120])
                blocs[n] = avant.get(n) or ([[], []] if n == 'musique' else [])
    ba = [x for a in SERVICES for x in blocs['ba_' + a]] + blocs['cine']
    with ThreadPoolExecutor(10) as p:
        list(p.map(lambda x: 'fond' in x or habiller_yt(x), ba))
    # une bande-annonce connue sert aussi au même titre du Top 10
    par = {cle(x['t']): x for x in ba}
    for x in blocs['nf_films'] + blocs['nf_series']:
        b = par.get(cle(x['t']))
        if b:
            x['yt'], x['zv'] = b['yt'], b['z']
    try:  # noms français et couleurs des équipes, pour la télé qui lit les scores toute seule
        if len(memo.get('couleurs', {})) < 100:
            with ThreadPoolExecutor(4) as p:
                list(p.map(equipes, LIGUES))
    except Exception as e:
        print('  équipes', repr(e)[:80])
    foot = {'noms': NOMS_FR, 'compet': COMPET, 'couleurs': memo.get('couleurs') or (ancien.get('foot') or {}).get('couleurs') or {}}
    d = {'maj': int(time.time()), 'blocs': blocs, 'erreurs': erreurs, 'chaines': chaines, 'foot': foot}
    ecrire(FICHIER, d)
    ecrire(MEMO, memo)
    print('Données prêtes en %.1f s, sources en panne : %s' % (time.time() - t0, erreurs or 'aucune'))
    return d


def rafraichir():
    if en_cours.acquire(blocking=False):
        try:
            return construire(CHAINES)
        finally:
            en_cours.release()


def trouver_chaine(nom):
    nom = nom.strip().lstrip('@')
    if not re.fullmatch(r'[\w.\-]{2,40}', nom):
        raise ValueError('Nom de chaîne invalide')
    try:
        h = lire('https://www.youtube.com/@' + urllib.parse.quote(nom)).decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError('Chaîne introuvable, vérifie le nom')
        raise
    m = re.search(r'"externalId":"(UC[\w-]{22})"', h)
    t = re.search(r'<meta property="og:title" content="([^"]+)"', h)
    if not m:
        raise ValueError('Chaîne introuvable, vérifie le nom')
    return m[1], html.unescape(t[1]) if t else nom


gardes = {}


def garder(cle_, duree, calcul):
    """Garde un résultat en mémoire ; si la source tombe, rend le dernier connu."""
    g = gardes.get(cle_)
    if g and time.time() - g[0] < duree:
        return g[1]
    try:
        v = calcul()
    except Exception as e:
        if g is None:
            raise
        print('  source', cle_, repr(e)[:90])
        v = g[1]
    gardes[cle_] = (time.time(), v)
    return v


def meteo(ville):
    la, lo = VILLES[ville]
    d = json.loads(lire('https://api.open-meteo.com/v1/forecast?latitude=%s&longitude=%s&current=temperature_2m,weather_code,is_day&daily=sunrise,sunset&forecast_days=1&timezone=Europe%%2FBrussels' % (la, lo)))
    c = d['current']
    return {'t': round(c['temperature_2m']), 'code': c['weather_code'], 'jour': c['is_day'], 'lever': d['daily']['sunrise'][0][-5:], 'coucher': d['daily']['sunset'][0][-5:]}


# ---------- Chaînes YouTube d'un profil ----------
def videos_de(ids):
    def un(i):
        def calcul():
            x = ET.fromstring(lire('https://www.youtube.com/feeds/videos.xml?playlist_id=UULF' + i[2:]))
            nom = x.findtext('a:author/a:name', '', NS)
            return [dict(e, c=nom) for e in flux(i, x)[:5]]
        try:
            return garder('yt-' + i, 1200, calcul)
        except Exception as e:
            print('  chaîne', i, repr(e)[:80])
            return []
    with ThreadPoolExecutor(8) as p:
        tout = sorted((e for l in p.map(un, ids) for e in l), key=lambda e: e['d'], reverse=True)[:24]
        out = [{'id': 'yt-' + e['v'], 'k': 'video', 'app': 'youtube', 't': e['t'], 'yt': e['v'], 'chaine': e['c'], 'vues': e['n'], 'date': e['d'], 'infos': [], 'o': ''} for e in tout]
        list(p.map(habiller_yt, out))
    return out


# ---------- Streamers Twitch ----------
def deca(quoi, nom):
    return lire('https://decapi.me/twitch/%s/%s' % (quoi, nom), 10).decode('utf-8', 'replace').strip()


def en_direct(nom):
    """L'aperçu Twitch redirige vers une image « 404 » quand le streamer est hors ligne."""
    c = http.client.HTTPSConnection('static-cdn.jtvnw.net', timeout=10, context=SSL)
    try:
        c.request('HEAD', '/previews-ttv/live_user_%s-320x180.jpg' % nom)
        return c.getresponse().status == 200
    finally:
        c.close()


def streamer(nom):
    def calcul():
        with ThreadPoolExecutor(4) as p:
            image = p.submit(souvenir, 'tw-' + nom, lambda: deca('avatar', nom))
            f = {q: p.submit(deca, q, nom) for q in (('title', 'game', 'viewercount', 'uptime') if en_direct(nom) else ('title',))}
            g = {q: x.result() for q, x in f.items()}
        d = {'login': nom, 'avatar': image.result() or '', 'titre': g['title'], 'live': 'uptime' in g and 'offline' not in g['uptime']}
        if d['live']:
            h = re.search(r'(\d+) day', g['uptime']), re.search(r'(\d+) hour', g['uptime']), re.search(r'(\d+) minute', g['uptime'])
            d.update(jeu=g['game'], vues=int(g['viewercount']) if g['viewercount'].isdigit() else 0, minutes=sum(int(m[1]) * k for m, k in zip(h, (1440, 60, 1)) if m))
        return d
    return garder('tw-' + nom, 100, calcul)


def streamers(noms):
    def un(n):
        try:
            return streamer(n)
        except Exception as e:
            print('  streamer', n, repr(e)[:80])
            return {'login': n, 'avatar': memo.get('tw-' + n) or '', 'titre': '', 'live': False}
    with ThreadPoolExecutor(4) as p:
        return list(p.map(un, noms))


def trouver_streamer(nom):
    a = deca('avatar', nom)
    if not a.startswith('https://'):
        raise ValueError('Streamer introuvable, vérifie le nom')
    memo['tw-' + nom] = a
    return {'id': nom, 'avatar': a}


# ---------- Matchs ----------
ESPN = 'https://site.api.espn.com/apis/site/v2/sports/soccer/'
LIGUES = {'bel.1': 'Pro League', 'fra.1': 'Ligue 1', 'eng.1': 'Premier League', 'esp.1': 'Liga', 'ita.1': 'Serie A', 'ger.1': 'Bundesliga', 'ned.1': 'Eredivisie', 'pays': 'Équipes nationales'}
NOMS_FR = {'Club Brugge': 'Club Bruges', 'Cercle Brugge': 'Cercle Bruges', 'KAA Gent': 'La Gantoise', 'KV Mechelen': 'Malines', 'KV Kortrijk': 'Courtrai', 'OH Leuven': 'OH Louvain', 'Sint-Truidense': 'Saint-Trond', 'Standard Liege': 'Standard', 'Royal Charleroi': 'Charleroi', 'Waasland-Beveren': 'Beveren', 'Zulte-Waregem': 'Zulte Waregem', 'Belgium': 'Belgique', 'France': 'France', 'Germany': 'Allemagne', 'Spain': 'Espagne', 'Italy': 'Italie', 'Netherlands': 'Pays-Bas', 'England': 'Angleterre', 'Portugal': 'Portugal', 'Morocco': 'Maroc', 'Algeria': 'Algérie', 'Tunisia': 'Tunisie', 'Senegal': 'Sénégal', 'Türkiye': 'Turquie', 'Switzerland': 'Suisse', 'Croatia': 'Croatie', 'Brazil': 'Brésil', 'Argentina': 'Argentine', 'Poland': 'Pologne', 'Wales': 'Pays de Galles', 'Scotland': 'Écosse', 'Ukraine': 'Ukraine', 'Congo DR': 'RD Congo', 'Ivory Coast': 'Côte d’Ivoire', 'Greece': 'Grèce', 'Austria': 'Autriche', 'Denmark': 'Danemark', 'Sweden': 'Suède', 'Norway': 'Norvège'}
COMPET = {'Belgian Pro League': 'Pro League', 'French Ligue 1': 'Ligue 1', 'English Premier League': 'Premier League', 'Spanish LALIGA': 'Liga', 'Italian Serie A': 'Serie A', 'German Bundesliga': 'Bundesliga', 'Dutch Eredivisie': 'Eredivisie', 'UEFA Champions League': 'Ligue des champions', 'UEFA Europa League': 'Ligue Europa', 'UEFA Conference League': 'Ligue Conférence', 'UEFA Nations League': 'Ligue des nations', 'Club Friendly': 'Match amical', 'International Friendly': 'Match amical', 'FIFA World Cup': 'Coupe du monde'}


def espn(chemin):
    return json.loads(lire(ESPN + chemin, 12))


def equipe(t):
    n = t.get('shortDisplayName') or t.get('displayName') or ''
    logo = (t.get('logos') or [{}])[0].get('href') or t.get('logo') or ''
    return {'id': t['id'], 'nom': NOMS_FR.get(n, n), 'logo': logo, 'c': '#' + (t.get('color') or '3a4152').lower()}


def equipes(ligue):
    def calcul():
        l = [equipe(x['team']) for x in espn(('fifa.world' if ligue == 'pays' else ligue) + '/teams')['sports'][0]['leagues'][0]['teams']]
        return sorted(l, key=lambda e: cle(e['nom']))
    l = garder('eq-' + ligue, 86400, calcul)
    memo.setdefault('couleurs', {}).update({e['id']: e['c'] for e in l})
    return l


def match(e):
    c = e['competitions'][0]
    st = c.get('status') or e.get('status')
    m = {'id': 'ma-' + e['id'], 'date': e['date'], 'etat': st['type']['state'], 'minute': st.get('displayClock') or '', 'mi': st['type'].get('name') == 'STATUS_HALFTIME',
         'comp': COMPET.get((e.get('league') or {}).get('name'), (e.get('league') or {}).get('name') or '')}
    for t in c['competitors']:
        q = equipe(t['team'])
        q['c'] = memo.get('couleurs', {}).get(q['id']) or q['c']
        n = t.get('score')
        q['score'] = (n.get('displayValue') if isinstance(n, dict) else n) or ''
        m['dom' if t.get('homeAway') == 'home' else 'ext'] = q
    return m


def matchs_de(i):
    def calcul():
        with ThreadPoolExecutor(2) as p:
            a, b = p.map(espn, ('all/teams/%s/schedule?fixture=true' % i, 'all/teams/%s/schedule' % i))
        la = [(match(e), (e.get('league') or {}).get('slug')) for e in a.get('events', [])]
        maintenant = datetime.now(timezone.utc)
        def ecart(m):
            return (datetime.fromisoformat(m['date'].replace('Z', '+00:00')) - maintenant).total_seconds() / 3600
        for n, (m, ligue) in enumerate(la):  # commencé depuis peu : le calendrier ne donne pas toujours le score en direct
            if -3.5 < ecart(m) < .1 and ligue:
                for e in espn(ligue + '/scoreboard').get('events', []):
                    if 'ma-' + e['id'] == m['id']:
                        e['league'] = {'name': None}
                        la[n] = (dict(match(e), comp=m['comp']), ligue)
        faits = sorted((match(e) for e in b.get('events', [])), key=lambda m: m['date'], reverse=True)
        faits = [m for m in faits if m['etat'] == 'post' and ecart(m) > -24 * 45][:1]
        return faits + [m for m, _ in la if m['etat'] == 'in' or ecart(m) > -3.5][:2]
    g = gardes.get('ma-' + i)
    direct = g and any(m['etat'] == 'in' or abs((datetime.fromisoformat(m['date'].replace('Z', '+00:00')) - datetime.now(timezone.utc)).total_seconds()) < 9000 for m in g[1])
    return garder('ma-' + i, 50 if direct else 900, calcul)


def matchs(ids):
    if len(memo.get('couleurs', {})) < 100:  # couleurs des maillots, une seule fois
        with ThreadPoolExecutor(4) as p:
            list(p.map(equipes, LIGUES))
        ecrire(MEMO, memo)
    with ThreadPoolExecutor(4) as p:
        vus = {m['id']: m for l in p.map(matchs_de, ids) for m in l}
    l = sorted(vus.values(), key=lambda m: m['date'])
    return [m for m in l if m['etat'] == 'in'] + [m for m in l if m['etat'] == 'pre'] + [m for m in reversed(l) if m['etat'] == 'post']


PHOTOS = os.path.join(ICI, 'photos')
os.makedirs(PHOTOS, exist_ok=True)


def liste(q, k, motif, maxi):
    """Liste d'identifiants reçue de la page : chacun doit avoir la bonne forme."""
    l = [x for x in q.get(k, '').split(',') if x][:maxi]
    if any(not re.fullmatch(motif, x) for x in l):
        raise ValueError('demande invalide')
    return l


def assembler():
    """Réunit les modules de l'accueil, dans l'ordre de leur numéro, dans une seule fonction privée."""
    d = os.path.join(ICI, 'accueil')
    t = '// Accueil TV. Assemblé à partir des modules du dossier « accueil » : ne pas modifier ici.\n(function () {\n'
    for f in sorted(os.listdir(d)):
        if f.endswith('.js'):
            with open(os.path.join(d, f), encoding='utf-8') as g:
                t += '\n  // ===== %s =====\n%s' % (f[3:-3], g.read())
    return t + '})();\n'


DOSSIER = os.path.abspath(sys.argv[2]) if len(sys.argv) > 2 and os.path.isdir(sys.argv[2]) else ICI  # essai d'une autre version


class H(SimpleHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def __init__(self, *a, **k):
        super().__init__(*a, directory=DOSSIER, **k)

    def log_message(self, f, *a):
        if '/api/' in self.path:
            print(self.path[:100], a[1] if len(a) > 1 else '')

    def end_headers(self):
        if '/api/' not in self.path:
            self.send_header('Cache-Control', 'no-cache')
        super().end_headers()

    def json(self, d, code=200):
        b = json.dumps(d, ensure_ascii=False).encode()
        z = 'gzip' in self.headers.get('Accept-Encoding', '')
        if z:
            b = gzip.compress(b, 5)
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        if z:
            self.send_header('Content-Encoding', 'gzip')
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        if u.path.startswith(('/cache', '/relais.py', '/__pycache__')):
            return self.send_error(404)
        if u.path == '/app.js' and not os.path.exists(os.path.join(DOSSIER, 'app.js')):  # les modules du dossier « accueil » ne font qu'un
            b = assembler().encode()
            self.send_response(200)
            self.send_header('Content-Type', 'text/javascript; charset=utf-8')
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            return self.wfile.write(b)
        if not u.path.startswith('/api/'):
            return super().do_GET()
        try:
            if u.path == '/api/accueil':
                d = None if q.get('force') else charger(FICHIER, None)
                if d is None:
                    with en_cours:  # attend une éventuelle mise à jour déjà lancée
                        d = construire(CHAINES) if q.get('force') or not os.path.exists(FICHIER) else charger(FICHIER, {})
                elif time.time() - d['maj'] > FRAIS:
                    threading.Thread(target=rafraichir, daemon=True).start()  # réponse immédiate, mise à jour derrière
                return self.json(d)
            if u.path == '/api/meteo':
                v = q.get('ville', 'Bruxelles')
                if v not in VILLES:
                    raise ValueError('ville inconnue')
                return self.json(garder('meteo-' + v, 900, lambda: meteo(v)))
            if u.path == '/api/videos':
                return self.json({'videos': videos_de(liste(q, 'c', r'UC[\w-]{22}', 20))})
            if u.path == '/api/chaine':
                i, n = trouver_chaine(q.get('nom', ''))
                return self.json({'id': i, 'nom': n})
            if u.path == '/api/lives':
                return self.json({'lives': streamers(liste(q, 'n', r'\w{2,25}', 12))})
            if u.path == '/api/streamer':
                n = q.get('nom', '').strip().lstrip('@').lower()
                if not re.fullmatch(r'\w{2,25}', n):
                    raise ValueError('Nom de streamer invalide')
                return self.json(trouver_streamer(n))
            if u.path == '/api/equipes':
                if q.get('l') not in LIGUES:
                    raise ValueError('ligue inconnue')
                return self.json({'equipes': equipes(q['l'])})
            if u.path == '/api/matchs':
                return self.json({'matchs': matchs(liste(q, 'e', r'\d{1,8}', 6))})
            if u.path == '/api/brut':  # essai de la version télé sur le PC : seulement les sources connues
                c = urllib.parse.urlparse(q.get('u', ''))
                if c.scheme != 'https' or c.hostname not in ('www.youtube.com', 'decapi.me', 'site.api.espn.com', 'api.open-meteo.com', 'cdn.jsdelivr.net', 'www.netflix.com'):
                    raise ValueError('source inconnue')
                b = lire_netflix(c.path).encode() if c.hostname == 'www.netflix.com' else lire(q['u'])
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain; charset=utf-8')
                self.send_header('Content-Length', str(len(b)))
                self.end_headers()
                return self.wfile.write(b)
            if u.path == '/api/photos':
                return self.json({'photos': sorted(f for f in os.listdir(PHOTOS) if f.lower().endswith(('.jpg', '.jpeg', '.png', '.webp')))})
            if u.path == '/api/extrait':
                n = int(q.get('n', '0'))
                connus = {x.get('lien') for b in ('nf_films', 'nf_series', 'ba_netflix') for x in charger(FICHIER, {}).get('blocs', {}).get(b, [])}
                if n not in connus:
                    raise ValueError('titre inconnu')
                if not valable(n, 600):
                    fiche_netflix(n)
                return self.json({'mp4': extraits[n][0]} if n in extraits else {})
            self.json({'erreur': 'inconnu'}, 404)
        except ValueError as e:
            self.json({'erreur': str(e)}, 400)
        except Exception as e:
            print('  erreur', self.path, repr(e))
            self.json({'erreur': 'Le service ne répond pas, réessaie'}, 502)


def valable(n, marge):
    return n in extraits and extraits[n][1] - time.time() > marge


def boucle():
    while True:
        d = charger(FICHIER, None)
        if d is None or time.time() - d['maj'] > FRAIS:
            d = rafraichir() or d
        # prépare à l'avance les bandes-annonces du Top 10, deux par deux, pour un démarrage immédiat
        b = (d or {}).get('blocs', {})
        l = [x['nf'] for c in zip(b.get('nf_films', []), b.get('nf_series', [])) for x in c if not valable(x['nf'], 3600)]
        if l:
            def un(n):
                try:
                    fiche_netflix(n)
                except Exception as e:
                    print('  extrait', n, repr(e)[:80])
            with ThreadPoolExecutor(2) as p:
                list(p.map(un, l))
            ecrire(LIENS, extraits)
            print('Bandes-annonces Netflix prêtes : %d sur %d' % (sum(valable(n, 3600) for n in l), len(l)))
        time.sleep(60)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
    if '--publier' in sys.argv:  # sur GitHub, chaque lundi : écrit le fichier que la télé vient lire
        FICHIER = sys.argv[sys.argv.index('--publier') + 1]
        d = construire(CHAINES)
        vides = [n for n, b in d['blocs'].items() if not b or n == 'musique' and not b[0]]
        print('Blocs vides :', vides or 'aucun')
        sys.exit(1 if len(d['erreurs']) > 5 else 0)
    elif '--extraits' in sys.argv:  # sur GitHub, toutes les 4 h : liens des bandes-annonces Netflix
        FICHIER, sortie = sys.argv[sys.argv.index('--extraits') + 1:][:2]
        b = charger(FICHIER, {}).get('blocs', {})
        ids = sorted({x['lien'] for n in ('nf_films', 'nf_series', 'ba_netflix') for x in b.get(n, []) if x.get('lien')})
        extraits.clear()

        def lien(n):
            for essai in range(2):
                try:
                    return fiche_netflix(n)
                except Exception as e:
                    print('  extrait', n, repr(e)[:80])
                    time.sleep(3)
        with ThreadPoolExecutor(4) as p:
            list(p.map(lien, ids))
        print('%d liens sur %d titres' % (len(extraits), len(ids)))
        if len(extraits) < len(ids) / 3:
            sys.exit(1)
        ecrire(sortie, {str(k): list(v) for k, v in extraits.items()})
    elif '--une-fois' in sys.argv:
        construire(CHAINES)
    else:
        port = int(sys.argv[1]) if len(sys.argv) > 1 else 8791
        threading.Thread(target=boucle, daemon=True).start()
        print('Accueil TV sur http://localhost:%d' % port)
        ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
