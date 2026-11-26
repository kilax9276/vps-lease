# VPS Lease

HTTP API v1 для заказа одного VPS или группы Google Compute Engine. У каждого клиента свои Bearer-токен, каталог, шаблоны, лимиты и история. По умолчанию работает локальный симулятор. Реализация проверена с лабораторным проектом и HTTP-клиентом Spotbridge 2.0.

## Запуск симулятора

Нужны Python 3.10+ и зависимости из `requirements.txt`. В этой рабочей копии достаточно системного `python3`. Запускайте из корня репозитория. Переменные в примере создают разные случайные учётные данные.

```bash
export LEASE_LAB_TOKEN="$(openssl rand -hex 32)"
export LEASE_SPOTBRIDGE_TOKEN="$(openssl rand -hex 32)"
export VPS_LEASE_TOKEN="$LEASE_LAB_TOKEN"
python3 -m vpslease.server --config examples/simulator.json --state state --port 8710 &
server_pid=$!
```

Сервис слушает `127.0.0.1:8710`. Клиент читает `VPS_LEASE_TOKEN` и опционально `VPS_LEASE_URL`. В `state/` с режимом 0700 находятся журнал аренды и отдельный инвентарь симулятора. Сохраните оба при перезапуске. Для завершения своего процесса используйте `kill "$server_pid"`.

```bash
lease() { python3 -m vpslease.cli "$@"; }
lease catalog --country DE --architecture x86_64 --template-id ubuntu-ci-v1
lease plan examples/plan.json
id=$(python3 -c 'import uuid; print(uuid.uuid4())')
lease create "$id" examples/lease.json
lease wait "$id"
lease show "$id"
lease list --limit 10
lease release "$id"
lease wait "$id" --until deleted
```

Для группы используйте `lease create --group "$id" examples/group.json`, затем `wait`, `show`, `release` и `wait --until deleted` с тем же флагом. В файле примера фиксированные UUID двух узлов. Для новой группы сгенерируйте новые UUID группы и каждого участника. Для восстановления после потери ответа повторите прежний запрос с теми же UUID.

## API и политика аренды

Обработчики реализуют маршруты каталога, планов, аренд и групп из общего контракта. Схемы `LeaseCreate`, `PlanCreate`, `GroupCreate` и ответы находятся в `vpslease/contract-v1.json`. Коллекции принимают `?limit=1..100&cursor=<uuid>` и возвращают `items`, `next_cursor`. История удалённых ID входит в список. [Общий контракт](../spotbridge-coordination/CONTRACT.md)

- Каталог фильтруется по стране, региону, зоне, размеру, архитектуре, минимумам vCPU и MiB RAM, образу (`image`), шаблону, сети и рынку. В создании образ фиксирует выбранный шаблон. При выборе региона сервис берёт первую разрешённую зону, при выборе зоны использует её точно.
- План принимает разрешённые места и рынки, длительность в часах и исходящий трафик в GiB **на один узел за весь период**. По умолчанию оценка дана за час. Две строки `compute` разделяют CPU и RAM. Далее идут диск, IPv4, IPv6 и трафик. `lowest_cost` сортирует сопоставимые полные суммы. При пробелах остаётся порядок каталога, `complete=false` и причины в `candidates[].reasons`. Capacity выясняется при insert.
- Для заказа по плану используйте `candidates[i].request` целиком. План действителен 10 минут, привязан к владельцу и размеру группы. Для группы все участники используют один план, каждый может выбрать подходящего кандидата из него. При приёме заказа проверяются квота, текущие тарифицируемые ресурсы и лимит оценки USD/час. Лимит покрывает VM, диск и адреса. Сетевой трафик зависит от использования.
- `expires_at` задаёт окончание в RFC 3339. Для `test` по умолчанию действует `max_hours` из политики. Для `exit` и `relay` без срока аренда продолжается до освобождения или потери VM. Потеря Spot видна как `preempted`. Замена получает новый UUID по решению клиента.
- Опциональный `default_ttl_seconds` в политике проекта задаёт срок по умолчанию для заявок без `expires_at`, в том числе `exit` и `relay`. Срок должен укладываться в `max_hours`.
- Группа закрепляет членство и квоту одной транзакцией. В `partial` видны состояния всех узлов. Для `all_or_cleanup` отказ, потеря, истечение срока или удаление одного узла запускают очистку всей группы, в том числе после готовности. Отдельные проекты могут использовать одинаковый клиентский UUID.
- HTTP 202 означает, что действие принято. Подтверждение завершения даёт GET с `phase=deleted` и `cleanup_pending=false`. Ошибка авторизации Google, тайм-аут и несовпадение меток/числового ID сохраняют незавершённую очистку и квоту. В журнале остаются неизменяемый intent, project/zone/name, числовые ID VM и диска, UUID `requestId` и полученные имена зональных Operation. Эфемерные адреса живут вместе с NIC. Загрузочный диск имеет отдельный intent удаления.
- У каждого реального проекта разработки собственный проект GCP для OS Login. Одобренный образ должен поддерживать OS Login. Оператор выдаёт разработчику право OS Login и сетевой доступ к SSH в этом проекте. После `wait` используйте свой OS Login username, свой SSH-ключ и внешний IP из `resource.addresses`. В симуляторе используются адреса документационных диапазонов.
- Ссылка загрузки разрешена политикой выбранного шаблона. Для `mvpn-exit-v1` это `sb2-v1:<UUID поколения>` в metadata `spotbridge-bootstrap-ref`. UUID поколения закрепляется за арендой потребителя. Клиент получает безопасную проекцию исходного запроса. Spotbridge отвечает за проверку Google identity JWT, TTL, одноразовую выдачу комплекта и отзыв. [Согласование bootstrap](../spotbridge-coordination/reviews/vps-lease.md)

## Google adapter и цены

`python3 -m vpslease.dry_run` воспроизводит сверку project number через Resource Manager, проверку подсети, insert VM и два DELETE через офлайн-транспорт с фиксированными UUID. Флаги `--config`, `--owner` и `--request` меняют выбор. Методы, пути, параметры, типы полей и enum взяты из Compute v1 Discovery ревизии `20261106`. Хеш исходного документа сохранён в `vpslease/compute-v1.json`. Для проверки сохранённого оригинала выполните `python3 tools/snapshot_discovery.py compute.discovery.json | cmp - vpslease/compute-v1.json`. [Google Discovery](https://www.googleapis.com/discovery/v1/apis/compute/v1/rest) · [instances.insert](https://docs.cloud.google.com/compute/docs/reference/rest/v1/instances/insert) · [instances.delete](https://docs.cloud.google.com/compute/docs/reference/rest/v1/instances/delete)

После неоднозначного ответа адаптер ищет зональную операцию по UUID и сверяет цель. Для insert он также читает VM с сохранённым именем. При длительном простое, когда и операция, и VM уже недоступны и прошёл гарантированный час хранения операций, состояние остаётся неопределённым до сверки оператором. Для удаления выполняется проверка инвентаря с привязкой к меткам и числовому ID. Стенд предполагает эксклюзивное управление именами VM и дисков службой аренды. [Хранение операций Compute](https://docs.cloud.google.com/compute/docs/instances/viewing-compute-operations)

`examples/gce-stand.json` задаёт стенд с платным режимом, выключенным по умолчанию. После согласования проекта оператор подставляет project ID и достоверный project number, подсети, проверенные сочетания `verified_options`, разрешённые образы, service account приёмника, бюджет и действующие тарифы. Для экземпляров Spotbridge нужен подготовленный образ с адресом и CA его сервиса. Контроллеру нужны resourcemanager.projects.get, чтение подсети, VM, дисков и зональных операций, создание VM с диском и эфемерным адресом, удаление своих ресурсов и право привязки утверждённого VM service account. Образы, сеть, IAM, OS Login и доступ оператора предоставляются стендом заранее.

Для стандартного образа оператор может указать `startup_script_file` в доверенном шаблоне. Путь разрешается относительно файла конфигурации, абсолютный путь тоже допустим. Содержимое загружается при запуске, фиксируется в intent и передаётся в metadata `startup-script`. Для получения закрытого комплекта приёмник использует отдельный bootstrap-канал.

HTTP-сервис выбирает GCE только с профилем `provider=gce`, `allow_paid=true` в конфиге и флагом `--allow-paid`. Новая аренда также требует `allow_paid=true` у потребителя. Путь `LEASE_GOOGLE_TOKEN_FILE` указывает на закрытый файл с обновляемым короткоживущим OAuth access token. Для GCE используйте отдельный каталог состояния. Процесс слушает loopback. Для удалённого клиента нужен защищённый канал до него.

В симуляторе тариф синтетический. Для GCE используются ставки в USD с источником и `observed_at` для каждого компонента точного варианта. Оператор может задать `tariffs` в конфиге или `tariffs_file` относительно конфига. Истёкший `price_max_age_seconds` убирает сумму из расчёта. Новый процесс загружает обновлённый снимок. Отсутствующая ставка для обязательных ресурсов блокирует создание. Для нулевого объёма компонента сумма равна нулю.

`python3 -m vpslease.billing private/sku-bindings.json private/tariffs.json` читает страницы Google Cloud Billing Catalog и атомарно записывает снимок. Вход — массив объектов с точным `option` из каталога без `capacity` и таблицей `components`. Ключи компонентов — `cpu`, `ram`, `pd`, `ipv4`, `ipv6`, `egress`. Для каждого оператор задаёт действующий `sku`, `usage_type`, `billing_unit` и `estimate_units_per_billing_unit`. Например, для тарифа vCPU-час в единицах `h` коэффициент равен 1. Нужно проверить соответствие SKU машине, модели покупки, диску и направлению трафика. Сборщик проверяет регион, единицы и USD. Для ступенчатого тарифа явное `tier_policy: "upper_bound"` оценивает весь объём по максимальной ставке и отмечает это в источнике оценки. Без этой политики цена ступенчатого SKU остаётся неизвестной. Отсутствующие SKU и несопоставимые ставки также остаются неизвестными. Кредиты и договорные скидки учитывает оператор. [Google Billing Catalog](https://docs.cloud.google.com/billing/docs/reference/rest/v1/services.skus/list)

## Вход в панели на 62

Откройте панель из сети, чей публичный IPv4 есть в списке Spotbridge v1,
и войдите под общей учётной записью HTTP Basic для админок на 62. Обе панели
работают в режиме просмотра. [VPS Lease](https://62.146.176.207:9443/lease-admin/)
· [Spotbridge 2.0](https://62.146.176.207:9443/spotbridge2/)

Служба `deploy/vps-lease-admin.service` читает рабочий журнал и слушает
`127.0.0.1:8722`. Скопируйте `deploy/vps-lease-admin-public.nginx.conf` в
`/etc/nginx/spotbridge-admin-public.d/lease.conf`. Общий HTTPS server
проверяет фактический адрес TCP-клиента по списку из
`/etc/spotbridge/web-access.json` и требует HTTP Basic. Nginx отправляет
локальной службе её собственный токен из закрытого файла
`/etc/nginx/service-admin-secrets/lease.conf`. Токен совпадает со значением
`VPS_LEASE_ADMIN_PROXY_TOKEN` в `/etc/vps-lease/admin.env`.

Старый SSH-путь отвечает перенаправлением на HTTPS. MVPN использует HTTPS
на 62 для ссылок на обе панели.

## Проверки

```bash
python3 -m unittest discover -v
python3 -m vpslease.dry_run
python3 ../spotbridge-coordination/check_contract.py
python3 tools/spotbridge_smoke.py --peer /var/www/spotbridge2
```

Команда `spotbridge_smoke.py` запускает оба HTTP-сервиса с временными базами и проверяет аренду до `bootstrapping` и освобождение на обоих рынках. Отдельный тест `/var/www/spotbridge2/tests/run-network-lab` проводит пакеты MVPN через изолированные сетевые пространства. Результаты и границы покрытия приведены в [STATUS.md](STATUS.md).

На 62 команда `sudo unshare --net -- python3 -B -m tests.admin_https_stand` проверяет наследование IP-допуска и HTTP Basic общим HTTPS server. Она запускает Nginx и симулятор аренды внутри отдельного сетевого пространства.
