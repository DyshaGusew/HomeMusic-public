# HomeMusic на домашнем Debian с установленным Caddy

Сначала определите путь SSD через `lsblk -o NAME,MODEL,SIZE,ROTA,FSTYPE,MOUNTPOINTS` и `findmnt -T /путь`.
Используйте уже смонтированный диск с постоянным монтированием после перезагрузки. Каталог для музыки
должен принадлежать пользователю, выполняющему настройку. Песни сохраняются в library в исходном формате,
временные копии идут в staging, базы Hub и Navidrome хранятся в именованных томах Docker.
Сохраняйте резервные копии томов, каталога музыки и .env отдельно от сервера.

В корне свежей установки с Docker Compose 2.24.4+ выполните команды, заменив путь и домен своими.

```bash
python3 scripts/init-home.py /mnt/ssd/homemusic example.com --analysis cpu
docker compose config -q
docker compose up -d --build
docker compose ps
curl -fsS http://127.0.0.1:8080/healthz
```

Инициализация выполняется только один раз. Файл .env выбирает Compose через COMPOSE_FILE.
Без --analysis cpu устанавливается облегчённая версия без анализа. Для включения позже замените
docker-compose.home.yml на docker-compose.night.yml в COMPOSE_FILE и задайте EMBEDDER_URL=http://embedder:8090,
затем повторите up с --build. Не отправляйте .env и вывод docker compose config без -q в чат.

До публикации подключитесь с ноутбука через SSH с параметром -L 14533:127.0.0.1:4533.
Откройте http://127.0.0.1:14533 и создайте первого администратора Navidrome с именем и паролем из
NAVIDROME_ADMIN_USER и NAVIDROME_ADMIN_PASSWORD. После этого добавьте оба блока Caddyfile.home в существующий
/etc/caddy/Caddyfile, сохранив Grafana. Проверьте конфигурацию и примените её.

```bash
sudo caddy validate --config /etc/caddy/Caddyfile && sudo systemctl reload caddy
```

HomeMusic доступен на music.example.com, Navidrome на navidrome.example.com. Вход одинаковый.
Порты 4533 и 8080 привязаны к localhost. Если исходящие запросы YouTube требуют прокси, используйте
OUTBOUND_PROXY и OUTBOUND_PROXY_HOSTS из README и подключите Hub к сети прокси.

## Ночной анализ

В режиме cpu анализ использует два потока и окно 01–06 по Москве. Измените EMBEDDER_HOURS в .env,
например на 23-07, и выполните docker compose up -d. Вне окна анализ заканчивает уже взятую работу
и освобождает модель. Очередь и готовые векторы остаются доступны. Текстовый запрос к самой модели
вне окна получает 503. Миксы не ждут новых векторов. Модель и её веса загружаются отдельно при первом запуске.

Когда в library уже есть музыка, днём запустите замер. Исключите одновременную загрузку двух моделей.
Ручной тест выполняется независимо от ночного расписания.

```bash
docker compose run --rm --no-deps embedder python -m app.bench --songs 12 --device cpu
```

Время вычислений в секундах приблизительно равно количеству треков, делённому на model_songs_per_s.
Загрузка весов, декодирование и получение превью от внешних сервисов занимают дополнительное время.
Для просмотра прогресса используйте docker compose logs --tail=50 embedder.

### Разовый анализ накопившейся очереди

Для установкаи с docker-compose.night.yml после обновления файлов проекта выполните из его корня

```bash
docker compose up -d --build hub embedder
nohup bash scripts/analysis-catchup.sh > "$HOME/homemusic-analysis.log" 2>&1 < /dev/null &
```

Проверяйте ход работы командой `tail -n 15 ~/homemusic-analysis.log`. Скрипт временно
пересоздаёт embedder с лимитом 70% логических CPU Docker. Для всех пользователей вместе
сначала идут избранные треки, затем остальные по числу дослушиваний. Повторно ставятся
в очередь превью Deezer с HTTP 403. Завершённые задания и окончательные ошибки выбывают
из разового списка. Новый материал обрабатывается по обычному расписанию.

После опустошения списка или через 72 часа скрипт восстанавливает лимит Compose.
Если сервер перезагрузился или скрипт был аварийно остановлен, верните штатный режим вручную

```bash
docker compose exec -T embedder python -m app.catchup stop
docker compose up -d --no-deps embedder
```

### Память анализатора

Модель для аудио и текста работает в отдельном процессе внутри контейнера embedder.
По окончании окна анализа или после EMBEDDER_IDLE_UNLOAD_S секунд простоя (по умолчанию 300)
процесс завершается. Значение 0 отключает выгрузку по простою. Векторы остаются в SQLite,
и поиск по готовым векторам работает без загрузки модели. Следующий анализ потребует
времени на запуск модели. Проверить процессы и память можно командами

```bash
docker compose top embedder
docker stats --no-stream homemusic_embedder
```
