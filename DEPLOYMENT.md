# DMS backend deployment qeydləri

Bu sənəd lokal yoxlamaların nəticəsini və production dəyişikliklərindən əvvəl tələb olunan ardıcıllığı saxlayır. Heç bir production secret, parol və ya connection string bu fayla yazılmamalıdır.

## Hazırkı vəziyyət

- Render servisi `DMS_BE` `main` branch-dan işləyir və ASGI üçün `daphne -b 0.0.0.0 -p $PORT dms.asgi:application` start command istifadə edir.
- Render-də pre-deploy migration command hazırda boşdur. Bu səbəbdən GitHub push-u özü database migration icra etmir.
- `SECRET_KEY` kod tərəfindən məcburi oxunur. Dəyər yoxdursa startup qəsdən dayanır.
- `REDIS_URL` verilərsə Channels və cache Redis-ə keçir. Verilməzsə lokal fallback işləyir.
- Cache və Channels üçün hovuzlar ayrıca limitlənir (`REDIS_CACHE_MAX_CONNECTIONS` default 2,
  `REDIS_CHANNELS_MAX_CONNECTIONS` default 4). İstəyə görə `REDIS_CACHE_URL` və
  `REDIS_CHANNELS_URL` ilə iki ayrı Redis endpoint-i verilə bilər; mövcud `REDIS_URL`
  dəyişəni geriyə uyğun olaraq qalır.
- Bir Daphne prosesi üçün tətbiqin maksimum hovuz büdcəsi default olaraq 6 client-dir;
  çoxsaylı Render instance-larında bu rəqəm instance sayı ilə vurulmalı və Redis planının
  `maxclients` limitinin altında saxlanmalıdır.
- `dms_preflight` Redis PING ilə yanaşı `connected_clients/maxclients` və blocked client sayını
  secret göstərmədən yazır. Client limiti artıq doludursa, yalnız bu məlum keçid halında
  warning verib davam edir; digər Redis xətaları deploy-u dayandırır. Preflight client-i
  həmişə bağlanır və bu yoxlama heç bir Redis məlumatını silmir.
- `DJANGO_ALLOWED_HOSTS` və `CORS_ALLOWED_ORIGINS` dəyərləri environment-dan oxunur. Kodda təhlükəsiz localhost, GitHub Pages və Capacitor default-ları saxlanılıb.

## Production migration proseduru

Migration yalnız Neon `production` branch və `neondb` hədəfi ayrıca təsdiqləndikdən, backup/PITR bərpası yoxlanıldıqdan və deploy pəncərəsi razılaşdırıldıqdan sonra icra oluna bilər.

1. Eyni Render runtime mühitində secret dəyərləri göstərmədən `python manage.py dms_preflight --baseline 0014 --endpoint <Neon-compute-endpoint-id>` işlədilir.
2. `python manage.py showmigrations users` və `python manage.py migrate --plan` nəticələri saxlanılır.
3. Yazı trafikini qısa müddət dayandırmaq mümkün deyilsə migration başlanmır. `0008` adi indeks yaratdığı üçün böyük `users_message` cədvəlində yazıları gözlədə bilər.
4. Recovery nöqtəsi təsdiqlənəndən sonra `PGOPTIONS="-c lock_timeout=3s -c statement_timeout=60s" python manage.py migrate --noinput` işlədilir.
5. Əmrdən sonra `showmigrations users`, read-only schema yoxlaması və `/healthz/` endpoint-i yoxlanılır.

Bu migration qrafı `0007`–`0014` ardıcıllığını saxlayır. Tarixi migration faylları dəyişdirilməməlidir. `0014` mesaj əməliyyat sahələrini, bildiriş preview ayarını və cihaz üzrə receipt cədvəlini əlavə edir. İstifadəçi hesabları və autentifikasiya cədvəlləri silinmir. Mesaj tarixçəsinin silinməsi bu prosedurun bir hissəsi deyil.

## Rollback

Database migration-ı aşağı salmaqla rollback etmək olmaz. Sxem artıq tətbiq edildikdən sonra tətbiq rollback-i əvvəlki məlum commit-ə Git revert ilə aparılır və yeni sahələr üçün geriyə uyğun yazma davranışı saxlanılır. Bərpa yalnız təsdiqlənmiş Neon PITR proseduru ilə, ayrıca qərar və backup yoxlamasından sonra aparılır.

## Lokal sübut

- Əvvəlki PostgreSQL 17.12 izolyasiya testində `0006 -> 0014` tətbiqi təsdiqlənib; cari
  Redis lifecycle patch-i ilə `dms.test_settings` backend suite-i `44/44` keçib.
- `makemigrations --check --dry-run`, Django system check, frontend Node testləri və web build lokalda keçib.
- Bu nəticələr Neon production migration-ının icra edildiyini göstərmir.
