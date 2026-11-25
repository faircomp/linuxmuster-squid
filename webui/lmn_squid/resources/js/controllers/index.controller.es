// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
// ES5 on purpose (no arrow functions, template strings, let/const, classes): the package build
// concatenates the sources without babel. webui/build_plugin.py refuses ES2015 syntax.
angular.module('lmn.squid').controller('LMNSquidIndexController', function ($scope, $http, $window, $interval, messagebox, pageTitle, gettext, notify, $location) {
    'use strict';
    pageTitle.set(gettext('Squid proxy'));

    var API = '/api/lmn/squid';
    var NAME_FIELDS = ['school', 'role'];
    var TEXT_FIELDS = ['ad_group', 'internet_group', 'realm', 'visible_hostname', 'school_subnets', 'keytab_secret', 'image'];
    var NUMBER_FIELDS = ['http_port', 'cache_size_mb', 'log_retention_days', 'krb5_clockskew_seconds'];
    // Same rules as webui/lmn_squid/connections.py, checked here first for a readable message.
    var CONN_NAME_RE = /^[a-z0-9][a-z0-9-]{0,31}$/;
    var TOKEN_RE = /^[\x21-\x7e]{16,512}$/;
    var FINGERPRINT_RE = /^[0-9a-f]{64}$/;
    // State-changing requests always carry a JSON body and its Content-Type: the plugin refuses
    // anything else (views.check_same_origin), so a page of another site cannot reach it.
    var JSON_HEADERS = {'Content-Type': 'application/json;charset=utf-8'};
    function post(url, body) {
        return $http.post(url, body || {});
    }
    function del(url) {
        return $http.delete(url, {data: {}, headers: JSON_HEADERS});
    }

    $scope.connections = [];
    $scope.brokenConnections = [];
    $scope.runningJobs = [];
    $scope.servers = {};
    $scope.filter = {server: '', school: ''};
    $scope.loaded = false;
    $scope.connForm = null;
    $scope.instForm = null;
    $scope.detail = null;
    // School view: precomputed (see rebuildGroups), never built inside a watched expression.
    $scope.groups = [];
    $scope.downServers = [];

    // "by proxy server" | "by school", remembered per browser.
    var VIEW_KEY = 'lmn_squid.view';
    function storedView() {
        try {
            return $window.localStorage.getItem(VIEW_KEY) === 'school' ? 'school' : 'server';
        } catch (e) {
            return 'server';
        }
    }
    $scope.view = {mode: storedView()};
    $scope.setView = function (mode) {
        $scope.view.mode = mode === 'school' ? 'school' : 'server';
        try {
            $window.localStorage.setItem(VIEW_KEY, $scope.view.mode);
        } catch (e) {
            // private mode or storage disabled: the choice lasts for this page only
        }
        rebuildGroups();
    };

    // Dialogs close through these functions only: the <dialog> directive has its own scope,
    // where an inline `ng:click="detail = null"` would set a shadow property and the dialog
    // of the controller's scope stayed open (seen in webui7 7.3.44).
    $scope.closeConnForm = function () { $scope.connForm = null; };
    $scope.closeInstForm = function () { $scope.instForm = null; };
    $scope.closeDelete = function () { $scope.deleteDialog = null; };
    $scope.closeRemoveConn = function () { $scope.removeConnDialog = null; };

    function enc(value) {
        return encodeURIComponent(value);
    }

    // A readable sentence per field instead of the API's pattern ("must match ^[A-Za-z0-9]...").
    function fieldHint(field) {
        var hints = {
            name: gettext('Lower-case letters, digits and hyphens, at most 32 characters.'),
            url: gettext('Must be https://<address>:<port> (plain http only for 127.0.0.1).'),
            token: gettext('The token has 16 to 512 characters without spaces.'),
            token_reentry: gettext('Enter the token again: the address or the certificate changed.'),
            fingerprint: gettext('A SHA-256 fingerprint: 64 hex digits, with or without colons.'),
            schools: gettext('School names: letters, digits and hyphens, separated by commas.'),
            display_name: gettext('At most 64 characters.'),
            school: gettext('Letters, digits and hyphens, at most 31 characters.'),
            role: gettext('Letters, digits and hyphens, at most 31 characters.'),
            ad_group: gettext('A group name: letters, digits, dot, hyphen, underscore, space.'),
            internet_group: gettext('Group names separated by a colon, e.g. internet:one-internet.'),
            realm: gettext('The realm in upper case, e.g. SCHOOL.EXAMPLE.'),
            visible_hostname: gettext('A full host name (FQDN), e.g. proxy.school.example.'),
            keytab_secret: gettext('A file name in /etc/linuxmuster-squid/secrets, without slashes.'),
            fqdn: gettext('A full host name (FQDN), e.g. proxy.school.example.'),
            http_port: gettext('A port from 1 to 65535.'),
            school_subnets: gettext('Networks in CIDR form separated by spaces, e.g. 10.0.0.0/16.'),
            cache_size_mb: gettext('A whole number of megabytes.'),
            log_retention_days: gettext('From 1 to 3650 days.'),
            krb5_clockskew_seconds: gettext('From 300 to 7200 seconds.'),
            image: gettext('An image with :tag or @sha256:digest, or empty.'),
            access_log_enabled: gettext('Invalid value.')
        };
        return hints[field];
    }

    // One readable sentence for every failure the plugin reports (views.py, client.py).
    $scope.errorText = function (resp) {
        var data = (resp && resp.data) || {};
        if (resp && resp.status === 403 && !data.error) {
            return gettext('Access denied: global administrators only.');
        }
        var kinds = {
            too_old: gettext('The control plane of this proxy server is too old for this function: update linuxmuster-squid there first.'),
            unreachable: gettext('The proxy server is not reachable.'),
            timeout: gettext('The proxy server did not answer in time.'),
            fingerprint: gettext('The certificate of the proxy server does not match the pinned fingerprint. Nothing was sent.'),
            tls: gettext('TLS connection failed.'),
            auth: gettext('The proxy server refused the token.'),
            allowlist: gettext('The proxy server refuses the address of this server (tls_allowed_clients). Allow the address the school server uses: lmnsquid tls enable --allow <address> on the proxy host.'),
            content_type: gettext('Request refused: it did not come from this page.'),
            origin: gettext('Request refused: it did not come from this page.'),
            config: gettext('The connection file is damaged:'),
            job: gettext('The job could not be started.'),
            unknown_connection: gettext('Unknown connection.'),
            invalid: gettext('Invalid input.'),
            precheck: gettext('The precheck failed, see the list.'),
            hostkey: gettext('The host key is not (or no longer) confirmed: fetch it again and confirm it.'),
            busy: gettext('A job for this target is already running.')
        };
        var text = kinds[data.error];
        if (data.error === 'too_old' || data.error === 'precheck' || data.error === 'hostkey' || data.error === 'busy' || data.error === 'origin' || data.error === 'content_type') {
            return text;
        }
        if (data.error === 'config' || data.error === 'job') {
            return text + ' ' + (data.message || '');
        }
        if (!text) {
            var codes = {
                400: gettext('Bad request.'),
                404: gettext('Not found on the proxy server.'),
                409: gettext('Conflict on the proxy server.'),
                422: gettext('Invalid input.')
            };
            text = codes[data.status || resp.status] || gettext('Error on the proxy server.');
        }
        var detail = data.detail;
        if (angular.isArray(detail)) {
            // field errors are shown at their fields
            detail = '';
        } else if (detail && typeof detail !== 'string') {
            detail = angular.toJson(detail);
        }
        if (data.field) {
            return text;
        }
        return text + (detail ? ' ' + detail : (data.message ? ' ' + data.message : ''));
    };

    function fail(resp) {
        notify.error($scope.errorText(resp));
    }

    // API 422 details -> {field: readable message}
    function fieldErrors(resp) {
        var errors = {};
        var data = (resp && resp.data) || {};
        if (data.field) {
            errors[data.field] = (data.code && fieldHint(data.code)) || fieldHint(data.field) || gettext('Invalid input.');
        }
        if (angular.isArray(data.detail)) {
            data.detail.forEach(function (d) {
                var loc = d.loc || [];
                var field = loc[loc.length - 1] || '_';
                errors[field] = fieldHint(field) || String(d.msg || '').replace(/^Value error, /, '');
            });
        }
        return errors;
    }

    $scope.yesNo = function (value) {
        if (value === true) {
            return gettext('yes');
        }
        if (value === false) {
            return gettext('no');
        }
        return '–';
    };

    $scope.connLabel = function (name) {
        var found = $scope.connections.filter(function (c) { return c.name === name; })[0];
        return found ? found.display_name + ' (' + found.url + ')' : name;
    };

    // ------------------------------------------------------------ servers
    $scope.load = function () {
        $scope.loadError = null;
        $http.get(API + '/connections').then(function (resp) {
            // entries of the file that do not validate: shown with their reason, removable
            $scope.connections = resp.data.filter(function (c) { return !c.broken; });
            $scope.brokenConnections = resp.data.filter(function (c) { return c.broken; });
            $scope.loaded = true;
            rebuildGroups();
            $scope.connections.forEach(function (conn) {
                $scope.loadServer(conn.name);
            });
        }, function (resp) {
            $scope.loaded = true;
            $scope.loadError = $scope.errorText(resp);
        });
    };

    // Each server on its own request: one that is down never holds up the others.
    $scope.loadServer = function (name) {
        var server = $scope.servers[name] || {};
        server.loading = true;
        $scope.servers[name] = server;
        return $http.get(API + '/' + enc(name) + '/overview', {ignoreLoadingBar: true}).then(function (resp) {
            server.loading = false;
            server.error = null;
            server.version = resp.data.version;
            server.instances = resp.data.instances;
            rebuildGroups();
            loadActivity(name);
            openRoutedDetail();
            return server.instances;
        }, function (resp) {
            server.loading = false;
            server.error = $scope.errorText(resp);
            server.instances = [];
            rebuildGroups();
            return [];
        });
    };

    $scope.connByName = function (name) {
        return $scope.connections.filter(function (c) { return c.name === name; })[0];
    };

    // default-school first, then alphabetically
    function schoolOrder(a, b) {
        if (a === b) {
            return 0;
        }
        if (a === 'default-school') {
            return -1;
        }
        if (b === 'default-school') {
            return 1;
        }
        return a < b ? -1 : 1;
    }

    // One group per school: its instances from every server, plus schools named in a
    // connection's school tags that have no instance yet. Rebuilt when data or filters change.
    function rebuildGroups() {
        var bySchool = {};
        var add = function (school) {
            if (!bySchool[school]) {
                bySchool[school] = {school: school, rows: []};
            }
            return bySchool[school];
        };
        var down = [];
        $scope.connections.forEach(function (conn) {
            if ($scope.filter.server && $scope.filter.server !== conn.name) {
                return;
            }
            var server = $scope.servers[conn.name] || {};
            if (server.error) {
                down.push(conn);
            }
            conn.schools.forEach(function (s) { add(s); });
            (server.instances || []).forEach(function (inst) {
                add(inst.school).rows.push({key: conn.name + '/' + inst.name, conn: conn, inst: inst});
            });
        });
        $scope.groups = Object.keys(bySchool).sort(schoolOrder).filter(function (s) {
            return !$scope.filter.school || s === $scope.filter.school;
        }).map(function (s) {
            var g = bySchool[s];
            g.rows.sort(function (x, y) {
                return x.inst.name === y.inst.name ? (x.conn.display_name < y.conn.display_name ? -1 : 1) : (x.inst.name < y.inst.name ? -1 : 1);
            });
            return g;
        });
        $scope.downServers = down;
        var list = schools();
        if (!angular.equals(list, $scope.schoolList)) {
            $scope.schoolList = list;
        }
    }
    $scope.rebuildGroups = rebuildGroups;
    $scope.$watch('filter', rebuildGroups, true);

    // the schools of the filter menu: rebuilt with the groups (a template must not get a new
    // array per digest)
    $scope.schoolList = [];
    function schools() {
        var seen = {};
        $scope.connections.forEach(function (conn) {
            conn.schools.forEach(function (s) { seen[s] = true; });
            var server = $scope.servers[conn.name];
            ((server && server.instances) || []).forEach(function (i) { seen[i.school] = true; });
        });
        return Object.keys(seen).sort(schoolOrder);
    }

    $scope.serverVisible = function (conn) {
        if (!conn) {
            return false;
        }
        if ($scope.filter.server && $scope.filter.server !== conn.name) {
            return false;
        }
        if (!$scope.filter.school || (conn.schools || []).indexOf($scope.filter.school) >= 0) {
            return true;
        }
        var server = $scope.servers[conn.name];
        return ((server && server.instances) || []).some(function (i) { return i.school === $scope.filter.school; });
    };

    $scope.instanceVisible = function (inst) {
        return !!inst && (!$scope.filter.school || inst.school === $scope.filter.school);
    };

    // Bootstrap label class of a container state: green healthy/running, orange starting or
    // unhealthy, red stopped, grey unknown or no container.
    $scope.stateClass = function (inst) {
        var s = inst && inst.state;
        if (s && s.problem) {
            return 'danger';
        }
        if (!s || !s.exists) {
            return 'default';
        }
        if (!s.running) {
            return 'danger';
        }
        if (s.health && s.health !== 'healthy') {
            return 'warning';
        }
        return 'success';
    };

    // Known problems of the control plane (its "problem" field) in words; its English
    // problem_detail stays visible below as the exact reason.
    $scope.problemText = function (problem) {
        var texts = {
            keytab: gettext('The keytab file is missing on the proxy host or cannot be used. Use the "Keytab" button of the server, or put it there by hand (docs/keytab-and-dns.md), then start the instance.')
        };
        return texts[problem] || gettext('The proxy server reports a problem:');
    };

    $scope.stateText = function (inst) {
        var s = inst && inst.state;
        if (!s) {
            return gettext('unknown');
        }
        if (s.problem === 'keytab') {
            return gettext('keytab missing');
        }
        if (!s.exists) {
            return gettext('no container');
        }
        if (!s.running) {
            return gettext('stopped');
        }
        var health = {
            healthy: gettext('running, healthy'),
            unhealthy: gettext('running, unhealthy'),
            starting: gettext('running, starting')
        };
        return health[s.health] || gettext('running');
    };

    $scope.serverOp = function (conn, op) {
        var text = op === 'update-all' ?
            gettext('Update every instance of this server to the maintained image? Each instance rolls back on its own if it does not come up.') :
            gettext('Re-apply every instance definition of this server?');
        messagebox.show({text: text, positive: gettext('Run now'), negative: gettext('Cancel')}).then(function () {
            $scope.servers[conn.name].busy = true;
            post(API + '/' + enc(conn.name) + '/' + op).then(function (resp) {
                $scope.servers[conn.name].busy = false;
                var data = resp.data || {};
                // reconcile names its failures; update-all reports per instance
                var failed = data.failed || (data.results || []).filter(function (r) {
                    return r.error || r.failed_image;
                }).map(function (r) { return r.name; });
                // update-all never downgrades: an instance on a newer image, or one using the
                // filter or the activity log the maintained image lacks, stays (cold recheck N1)
                var kept = (data.results || []).filter(function (r) { return r.kept; }).map(function (r) { return r.name; });
                if (kept.length) {
                    notify.warning(gettext('Kept on their image (the maintained image is older or lacks the filter or the activity log they use):') + ' ' + kept.join(', '));
                }
                if (failed.length) {
                    notify.warning(gettext('Failed instances:') + ' ' + failed.join(', '));
                } else if (!kept.length) {
                    notify.success(gettext('Done.'));
                }
                $scope.loadServer(conn.name);
            }, function (resp) {
                $scope.servers[conn.name].busy = false;
                fail(resp);
                $scope.loadServer(conn.name);
            });
        });
    };

    // -------------------------------------------------------- connections
    $scope.addConnection = function () {
        $scope.connForm = {mode: 'add', data: {schools: ''}, errors: {}};
    };

    $scope.editConnection = function (conn) {
        var data = angular.copy(conn);
        data.schools = conn.schools.join(', ');
        data.token = '';
        $scope.connForm = {mode: 'edit', data: data, errors: {}, original: {url: conn.url, fingerprint: conn.fingerprint}};
    };

    function checkConnection(form) {
        var errors = {};
        var d = form.data;
        if (form.mode === 'add' && !CONN_NAME_RE.test(d.name || '')) {
            errors.name = fieldHint('name');
        }
        var url = (d.url || '').trim();
        if (!/^https:\/\/[^\/?#@]+\/?$/.test(url) && !/^http:\/\/(127\.[0-9.]+|localhost|\[::1\])(:[0-9]+)?\/?$/.test(url)) {
            errors.url = fieldHint('url');
        }
        var token = d.token || '';
        var fp = (d.fingerprint || '').replace(/[\s:]/g, '').toLowerCase();
        if ((form.mode === 'add' || token) && !TOKEN_RE.test(token)) {
            errors.token = fieldHint('token');
        } else if (form.mode === 'edit' && !token && form.original &&
                (url.replace(/\/$/, '') !== form.original.url || fp !== form.original.fingerprint)) {
            // the stored token goes only to the server it belongs to
            errors.token = fieldHint('token_reentry');
        }
        if (fp && !FINGERPRINT_RE.test(fp)) {
            errors.fingerprint = fieldHint('fingerprint');
        }
        if ((d.display_name || '').length > 64) {
            errors.display_name = fieldHint('display_name');
        }
        return errors;
    }

    $scope.saveConnection = function () {
        var form = $scope.connForm;
        form.error = null;
        form.errors = checkConnection(form);
        if (Object.keys(form.errors).length) {
            form.error = gettext('Please correct the marked fields.');
            return;
        }
        var body = {
            name: form.data.name,
            display_name: form.data.display_name,
            url: (form.data.url || '').trim(),
            token: form.data.token || '',
            fingerprint: form.data.fingerprint || '',
            schools: form.data.schools || '',
            fqdn: (form.data.fqdn || '').trim()
        };
        var req = form.mode === 'add' ?
            $http.post(API + '/connections', body) :
            $http.put(API + '/connections/' + enc(form.data.name), body);
        form.busy = true;
        req.then(function () {
            notify.success(gettext('Connection saved.'));
            $scope.connForm = null;
            $scope.load();
        }, function (resp) {
            form.busy = false;
            form.errors = fieldErrors(resp);
            form.error = $scope.errorText(resp);
        });
    };

    $scope.removeConnection = function (conn) {
        $scope.removeConnDialog = {conn: conn, disable: {account: false}};
    };

    $scope.confirmRemoveConnection = function () {
        var d = $scope.removeConnDialog;
        $scope.removeConnDialog = null;
        var url = API + '/connections/' + enc(d.conn.name);
        if (d.disable.account) {
            url += '?disable_account=1';
        }
        del(url).then(function (resp) {
            delete $scope.servers[d.conn.name];
            var account = resp.data && resp.data.account;
            if (account && account.ok) {
                notify.success(account.message);
            } else if (account) {
                notify.warning(account.message);
            }
            $scope.load();
        }, fail);
    };

    $scope.testConnection = function (conn) {
        $http.get(API + '/' + enc(conn.name) + '/test').then(function (resp) {
            notify.success(gettext('Connection works, version') + ' ' + resp.data.version);
        }, fail);
    };

    // ---------------------------------------------------------- instances
    function withSchema(connName, then) {
        $http.get(API + '/' + enc(connName) + '/schema').then(function (resp) {
            then((resp.data && resp.data.instance) || null);
        }, function (resp) {
            fail(resp);
            then(null);
        });
    }

    function schemaDefault(field) {
        var schema = $scope.instForm && $scope.instForm.schema;
        var prop = schema && schema.properties && schema.properties[field];
        return prop ? prop.default : undefined;
    }

    $scope.defaultImage = function () {
        return schemaDefault('image') || '–';
    };

    // Create always asks for the server unless it is clear: given (its own panel, the server
    // filter), the only connection, or from a school panel the one connection tagged with that
    // school. A school panel also fills in the school.
    $scope.createInstance = function (connName, school) {
        var target = connName || $scope.filter.server || '';
        if (!target && school) {
            var tagged = $scope.connections.filter(function (c) { return c.schools.indexOf(school) >= 0; });
            target = tagged.length === 1 ? tagged[0].name : '';
        }
        if (!target && $scope.connections.length === 1) {
            target = $scope.connections[0].name;
        }
        var data = {access_log_enabled: true};
        if (school) {
            data.school = school;
        }
        $scope.instForm = {mode: 'create', conn: target, data: data, errors: {}};
        if (target) {
            $scope.changeTarget();
        }
    };

    // The real defaults of the API as values (port, cache, retention, clock skew), not as
    // placeholders that look like values.
    $scope.changeTarget = function () {
        var form = $scope.instForm;
        form.errors = {};
        if (!form.conn) {
            return;
        }
        // A host set up from here knows its FQDN: the SPN host, the keytab the setup delivered
        // and the realm of this domain are the right values for a new instance.
        var conn = $scope.connByName(form.conn);
        if (form.mode === 'create' && conn && conn.fqdn) {
            form.data.visible_hostname = form.data.visible_hostname || conn.fqdn;
            form.data.keytab_secret = form.data.keytab_secret || 'proxy.keytab';
        }
        if (form.mode === 'create' && $scope.site && $scope.site.realm) {
            form.data.realm = form.data.realm || $scope.site.realm;
        }
        withSchema(form.conn, function (schema) {
            form.schema = schema;
            NUMBER_FIELDS.forEach(function (f) {
                var def = schemaDefault(f);
                var v = form.data[f];
                if ((v === undefined || v === null || v === '') && typeof def === 'number') {
                    form.data[f] = def;
                }
            });
        });
    };

    $scope.editInstance = function (conn, inst) {
        var data = angular.copy(inst);
        delete data.state;
        delete data.busy;
        $scope.instForm = {mode: 'edit', conn: conn.name, data: data, original: angular.copy(data), errors: {}};
        withSchema(conn.name, function (schema) { $scope.instForm.schema = schema; });
    };

    function instanceBody(form) {
        var body = {};
        var fields = (form.mode === 'create' ? NAME_FIELDS : []).concat(TEXT_FIELDS);
        fields.forEach(function (f) {
            var v = form.data[f];
            v = (v === undefined || v === null) ? '' : String(v).trim();
            if (form.mode === 'create') {
                if (v !== '') {
                    body[f] = v;
                }
            } else if (v !== ((form.original[f] === null || form.original[f] === undefined) ? '' : String(form.original[f]))) {
                // An emptied optional field (internet_group) is sent as null: the API clears it.
                body[f] = v === '' ? null : v;
            }
        });
        NUMBER_FIELDS.forEach(function (f) {
            var v = form.data[f];
            if (v === undefined || v === null || v === '') {
                return;
            }
            var n = parseInt(v, 10);
            var num = isNaN(n) ? v : n;
            if (form.mode === 'create' || num !== form.original[f]) {
                body[f] = num;
            }
        });
        if (form.mode === 'create' || form.data.access_log_enabled !== form.original.access_log_enabled) {
            body.access_log_enabled = !!form.data.access_log_enabled;
        }
        return body;
    }

    function finishInstanceForm(conn, warning) {
        $scope.instForm = null;
        $scope.loadServer(conn);
        if (warning) {
            notify.warning(warning);
        } else {
            notify.success(gettext('Instance saved.'));
        }
    }

    // The control plane stores a definition before it starts the container: a create or edit
    // can fail AFTER it was saved (e.g. the container did not become healthy). Then the dialog
    // closes and says so, instead of offering a second save that ends in a conflict.
    function storedAnyway(form, body, resp) {
        var reason = $scope.errorText(resp);
        if (form.mode === 'create') {
            var name = body.school + '-' + body.role;
            return $scope.loadServer(form.conn).then(function (instances) {
                var found = (instances || []).some(function (i) { return i.name === name; });
                return found ? gettext('Instance saved, but its container is not running:') + ' ' + reason : null;
            });
        }
        var url = API + '/' + enc(form.conn) + '/instances/' + enc(form.data.name);
        return $http.get(url).then(function (r) {
            var stored = r.data || {};
            var same = Object.keys(body).every(function (k) {
                return String(stored[k] === null || stored[k] === undefined ? '' : stored[k]) ===
                    String(body[k] === null || body[k] === undefined ? '' : body[k]);
            });
            return same ? gettext('Change saved, but the container is not running:') + ' ' + reason : null;
        }, function () {
            return null;
        });
    }

    $scope.saveInstance = function () {
        var form = $scope.instForm;
        form.error = null;
        form.errors = {};
        if (form.mode === 'create' && !form.conn) {
            form.errors._conn = gettext('Choose the proxy server first.');
            form.error = gettext('Please correct the marked fields.');
            return;
        }
        var body = instanceBody(form);
        var base = API + '/' + enc(form.conn) + '/instances';
        if (form.mode === 'edit' && Object.keys(body).length === 0) {
            $scope.instForm = null;
            return;
        }
        form.busy = true;
        var req = form.mode === 'create' ? $http.post(base, body) : $http.patch(base + '/' + enc(form.data.name), body);
        req.then(function () {
            finishInstanceForm(form.conn, null);
        }, function (resp) {
            if (resp.status === 422 || resp.status === 400) {
                form.busy = false;
                form.errors = fieldErrors(resp);
                form.error = $scope.errorText(resp) + (Object.keys(form.errors).length ? ' ' + gettext('Please correct the marked fields.') : '');
                return;
            }
            storedAnyway(form, body, resp).then(function (warning) {
                if (warning) {
                    finishInstanceForm(form.conn, warning);
                } else {
                    form.busy = false;
                    form.error = $scope.errorText(resp);
                }
            });
        });
    };

    $scope.deleteInstance = function (conn, inst) {
        $scope.deleteDialog = {conn: conn, inst: inst, keep: {logs: false}};
    };

    $scope.confirmDelete = function () {
        var d = $scope.deleteDialog;
        $scope.deleteDialog = null;
        var url = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '?keep_logs=' + (d.keep.logs ? 'true' : 'false');
        del(url).then(function () {
            notify.success(gettext('Instance deleted.'));
            $scope.loadServer(d.conn.name);
        }, fail);
    };

    $scope.action = function (conn, inst, action) {
        var run = function () {
            inst.busy = true;
            var url = API + '/' + enc(conn.name) + '/instances/' + enc(inst.name) + '/' + action;
            post(url, {}).then(function (resp) {
                inst.busy = false;
                var data = resp.data || {};
                if (action === 'update' && data.updated === false && data.failed_image) {
                    notify.warning(gettext('Not applied, rolled back:') + ' ' + (data.error || data.failed_image));
                } else {
                    notify.success(gettext('Done.'));
                }
                $scope.loadServer(conn.name);
            }, function (resp) {
                inst.busy = false;
                fail(resp);
                $scope.loadServer(conn.name);
            });
        };
        var confirm = {
            stop: [gettext('Stop this proxy instance? Its clients lose web access.'), gettext('Stop container')],
            restart: [gettext('Restart this proxy instance? Its clients lose web access for a moment.'), gettext('Restart container')],
            rollback: [gettext('Roll this instance back to its previous image?'), gettext('Roll back image')],
            update: [gettext('Update this instance to the maintained image? It rolls back if it does not come up.'), gettext('Update image')]
        }[action];
        if (confirm) {
            messagebox.show({text: confirm[0], positive: confirm[1], negative: gettext('Cancel')}).then(run);
        } else {
            run();
        }
    };

    // ---------------------------------------- page sections (E1: internet use, its audit log)
    var SECTIONS = ['servers', 'activity', 'audit'];
    function route() {
        return ($location && $location.search()) || {};
    }
    function setRoute(params, replace) {
        if (!$location) {
            return;
        }
        var loc = $location.search(params);
        if (replace && loc && loc.replace) {
            loc.replace();
        }
    }
    $scope.section = SECTIONS.indexOf(route().section) >= 0 ? route().section : 'servers';
    $scope.setSection = function (name) {
        $scope.section = name;
        setRoute(name === 'servers' ? {} : {section: name});
        if (name === 'activity') {
            $scope.connections.forEach(function (conn) { loadActivity(conn.name); });
        } else if (name === 'audit' && !$scope.audit.loaded) {
            $scope.loadAudit(0);
        }
    };

    // ---------------------------------------------- internet use per server (ADR-023)
    function loadActivity(name) {
        var server = $scope.servers[name] || {};
        $scope.servers[name] = server;
        return $http.get(API + '/' + enc(name) + '/activity', {ignoreLoadingBar: true}).then(function (resp) {
            var data = resp.data || {};
            var byName = {};
            (data.instances || []).forEach(function (a) {
                a.newRetention = a.retention_days;
                byName[a.name] = a;
            });
            server.activity = data;
            server.activityError = null;
            (server.instances || []).forEach(function (inst) { inst.activity = byName[inst.name] || null; });
            if ($scope.detail && $scope.detail.conn.name === name) {
                $scope.detail.activity = byName[$scope.detail.inst.name] || null;
                $scope.detail.activityTz = data.timezone;
            }
        }, function (resp) {
            server.activity = null;
            server.activityError = $scope.errorText(resp);
        });
    }

    function activityError(resp) {
        var detail = (resp && resp.data && resp.data.detail) || {};
        if (detail.code === 'ack_missing') {
            return gettext('Confirm the privacy notice first.');
        }
        if (detail.code === 'apply_failed') {
            var why = detail.message || '';
            if (why.indexOf('KeytabMissing') >= 0) {
                why = gettext('The keytab of the instance is missing (create it with the keytab button of the server).');
            } else if (why.indexOf('did not become healthy') >= 0) {
                why = gettext('The new container did not become healthy; the previous one runs on.');
            }
            return gettext('The internet use was not changed; the instance runs as before.') + ' ' + why;
        }
        return $scope.errorText(resp);
    }

    function putActivity(conn, a, body) {
        return $http.put(API + '/' + enc(conn.name) + '/instances/' + enc(a.name) + '/activity', body);
    }

    $scope.saveRetention = function (conn, a) {
        putActivity(conn, a, {enabled: a.enabled, retention_days: a.newRetention}).then(function () {
            notify.success(gettext('Retention saved'));
            loadActivity(conn.name);
        }, function (resp) {
            notify.error(activityError(resp));
        });
    };
    $scope.askEnable = function (conn, a) {
        $scope.enableDialog = {conn: conn, inst: a, retention: a.newRetention || a.retention_days, confirmed: false, busy: false, error: ''};
    };
    $scope.closeEnable = function () { $scope.enableDialog = null; };
    $scope.confirmEnable = function () {
        var dlg = $scope.enableDialog;
        dlg.busy = true;
        dlg.error = '';
        putActivity(dlg.conn, dlg.inst, {enabled: true, retention_days: dlg.retention, privacy_confirmed: dlg.confirmed === true}).then(function () {
            $scope.enableDialog = null;
            notify.success(gettext('Internet use switched on'));
            loadActivity(dlg.conn.name);
        }, function (resp) {
            dlg.busy = false;
            dlg.error = activityError(resp);
        });
    };
    $scope.askDisable = function (conn, a) {
        $scope.disableDialog = {conn: conn, inst: a, deleteData: false, busy: false, error: ''};
    };
    $scope.closeDisable = function () { $scope.disableDialog = null; };
    $scope.confirmDisable = function () {
        var dlg = $scope.disableDialog;
        dlg.busy = true;
        dlg.error = '';
        putActivity(dlg.conn, dlg.inst, {enabled: false, delete_data: dlg.deleteData === true}).then(function () {
            $scope.disableDialog = null;
            notify.success(gettext('Internet use switched off'));
            loadActivity(dlg.conn.name);
        }, function (resp) {
            dlg.busy = false;
            dlg.error = activityError(resp);
        });
    };

    // ----------------------------------------------------------- audit log (per server)
    $scope.auditActions = [
        {id: 'users', label: gettext('Class list')},
        {id: 'day', label: gettext('Student day')},
        {id: 'timeline', label: gettext('Heat map or minutes')},
        {id: 'domains', label: gettext('Most visited domains')},
        {id: 'blocked', label: gettext('Blocked attempts')},
        {id: 'search', label: gettext('Domain search')},
        {id: 'export', label: gettext('Export')},
        {id: 'settings', label: gettext('Settings changed')},
        {id: 'delete_data', label: gettext('Data deleted')}
    ];
    // An instance with the log on whose data do not arrive (cold recheck N2): the spool on the
    // proxy host is missing or not the control plane's (squid cannot write), or nothing came for
    // long. A string (a template must not get a new object per digest); '' when all is well.
    $scope.activityProblem = function (a, tz) {
        if (!a || !a.enabled || !a.usage) {
            return '';
        }
        if (a.usage.spool_ok !== true) {
            return gettext('On, but the spool on the proxy host is missing or not writable: restart the instance, the control plane repairs it then.');
        }
        var nowSec = Date.now() / 1000;
        var since = a.usage.last_data;
        if (!since) {
            var on = a.ack_at ? Date.parse(a.ack_at) / 1000 : 0;
            return on && nowSec - on > 3600 ? gettext('On, but no data since it was switched on') + ' (' + $scope.timeText(on, tz) + ')' : '';
        }
        return nowSec - since > 86400 ? gettext('On, but no data since') + ' ' + $scope.timeText(since, tz) : '';
    };

    // "Whose data" of an audit line, stored machine-readable by the bridge ("class 5a",
    // "user s5a1 domain x.example", ...), shown in German (cold check m3)
    $scope.auditScopeText = function (text) {
        var t = String(text || '');
        var m;
        if ((m = /^all visible users \((.*)\)$/.exec(t))) {
            return gettext('all visible people') + ' (' + m[1] + ')';
        }
        if (t === 'all schools') {
            return gettext('all schools');
        }
        if ((m = /^(school|class|project) (.+)$/.exec(t))) {
            return {school: gettext('school'), class: gettext('class'), project: gettext('project')}[m[1]] + ' ' + m[2];
        }
        if ((m = /^user (\S+)(?: domain (\S+))?(?: (\d{4}-\d{2}-\d{2}))?$/.exec(t))) {
            return gettext('person') + ' ' + m[1] + (m[2] ? ', ' + gettext('domain') + ' ' + m[2] : '') + (m[3] ? ', ' + m[3] : '');
        }
        return t;
    };
    $scope.auditActionLabel = function (id) {
        var found = $scope.auditActions.filter(function (k) { return k.id === id; })[0];
        return found ? found.label : id;
    };
    $scope.audit = {conn: '', days: 7, actor: '', action: '', offset: 0, entries: [], total: 0, loaded: false};
    $scope.loadAudit = function (offset) {
        var a = $scope.audit;
        if (!a.conn && $scope.connections.length) {
            a.conn = $scope.connections[0].name;
        }
        if (!a.conn) {
            return;
        }
        var params = {days: a.days || 7, offset: offset || 0};
        if (a.actor) {
            params.actor = a.actor;
        }
        a.error = null;
        $http.get(API + '/' + enc(a.conn) + '/activity/audit', {params: params}).then(function (resp) {
            a.entries = resp.data.entries || [];
            a.total = resp.data.total || 0;
            a.offset = offset || 0;
            a.loaded = true;
            a.tz = (($scope.servers[a.conn] || {}).activity || {}).timezone;
        }, function (resp) {
            a.error = $scope.errorText(resp);
        });
    };

    $scope.safesearchOn = function (inst) {
        var ss = (((inst && inst.state) || {}).filter || {}).safesearch || {};
        return Object.keys(ss).some(function (k) { return ss[k] && ss[k] !== 'off'; });
    };

    // ------------------------------------------- details: a page of its own (?conn=&name=&tab=)
    var TABS = ['status', 'filter', 'blocklist', 'allowlist', 'noauth', 'logs', 'access', 'activity'];
    // a thenable that goes on at once (nothing to confirm)
    var GO_ON = {then: function (fn) { fn(); }};

    function filterDirty() {
        var d = $scope.detail;
        return !!(d && d.tab === 'filter' && d.filter && d.filter.dirty);
    }
    function confirmDiscard() {
        if (!filterDirty()) {
            return GO_ON;
        }
        return messagebox.show({text: gettext('Discard the unsaved filter changes?'), positive: gettext('Discard'), negative: gettext('Cancel')}).then(function () {
            $scope.detail.filter.dirty = false;
        });
    }

    $scope.openDetail = function (conn, inst, tab) {
        $scope.detail = {conn: conn, inst: inst, tab: tab || 'status', logQuery: {tail: 200, grep: ''}, newDomain: ''};
        var server = $scope.servers[conn.name] || {};
        if (server.activity) {
            $scope.detail.activity = (server.activity.instances || []).filter(function (a) { return a.name === inst.name; })[0] || null;
            $scope.detail.activityTz = server.activity.timezone;
        }
        setRoute({conn: conn.name, name: inst.name, tab: $scope.detail.tab});
        $scope.loadTab($scope.detail.tab);
    };

    $scope.showTab = function (tab) {
        if (!$scope.detail || tab === $scope.detail.tab) {
            return;
        }
        confirmDiscard().then(function () {
            setRoute({conn: $scope.detail.conn.name, name: $scope.detail.inst.name, tab: tab}, true);
            $scope.loadTab(tab);
        });
    };

    $scope.closeDetail = function () {
        confirmDiscard().then(function () {
            $scope.detail = null;
            setRoute({});
        });
    };

    // opens the instance named in the address once its server has loaded (reload, a link)
    function openRoutedDetail() {
        var r = route();
        if (!r.conn || !r.name || ($scope.detail && $scope.detail.conn.name === r.conn && $scope.detail.inst.name === r.name)) {
            return;
        }
        var conn = $scope.connByName(r.conn);
        var server = $scope.servers[r.conn] || {};
        var inst = (server.instances || []).filter(function (i) { return i.name === r.name; })[0];
        if (conn && inst) {
            $scope.detail = null;
            $scope.openDetail(conn, inst, TABS.indexOf(r.tab) >= 0 ? r.tab : 'status');
        }
    }

    $scope.$on('$routeUpdate', function () {
        var r = route();
        if (!r.conn) {
            $scope.detail = null;
            $scope.section = SECTIONS.indexOf(r.section) >= 0 ? r.section : 'servers';
        } else if ($scope.detail && $scope.detail.conn.name === r.conn && $scope.detail.inst.name === r.name) {
            if (r.tab && r.tab !== $scope.detail.tab && TABS.indexOf(r.tab) >= 0) {
                $scope.loadTab(r.tab);
            }
        } else {
            openRoutedDetail();
        }
    });

    // leaving the instance page with unsaved filter changes: ask first
    $scope.$on('$locationChangeStart', function (event, next) {
        if (!filterDirty() || (next || '').indexOf('tab=filter') >= 0) {
            return;
        }
        event.preventDefault();
        confirmDiscard().then(function () {
            $window.location.href = next;
        });
    });

    $scope.loadTab = function (tab) {
        var d = $scope.detail;
        d.tab = tab;
        d.error = null;
        d.data = null;
        d.loading = true;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name);
        var done = function (resp) { d.loading = false; d.data = resp.data || {}; };
        var failed = function (resp) { d.loading = false; d.error = $scope.errorText(resp); };
        if (tab === 'filter') {
            loadFilterTab(d);
        } else if (tab === 'activity') {
            d.loading = false;
            loadActivity(d.conn.name);
        } else if (tab === 'status') {
            $http.get(base + '/status').then(done, failed);
        } else if (tab === 'logs' || tab === 'access') {
            var params = {tail: d.logQuery.tail};
            if (d.logQuery.grep) {
                params.grep = d.logQuery.grep;
            }
            $http.get(base + (tab === 'logs' ? '/logs' : '/logs/access'), {params: params}).then(done, failed);
        } else {
            $http.get(base + '/' + tab).then(done, failed);
        }
    };

    $scope.addDomain = function () {
        var d = $scope.detail;
        d.error = null;
        if (!(d.newDomain || '').trim()) {
            return;
        }
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        $http.post(base, {domain: d.newDomain}).then(function (resp) {
            d.data = resp.data;
            d.newDomain = '';
            d.dirty = true;
            $scope.reloadList();  // applied at once, no second step
        }, function (resp) {
            d.error = $scope.errorText(resp) + ' ' + gettext('Enter a domain such as example.org.');
        });
    };

    $scope.removeDomain = function (domain) {
        var d = $scope.detail;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        del(base + '/' + enc(domain)).then(function (resp) {
            d.data = resp.data;
            d.dirty = true;
            $scope.reloadList();
        }, function (resp) { d.error = $scope.errorText(resp); });
    };

    $scope.reloadList = function () {
        var d = $scope.detail;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        post(base + '/reload').then(function (resp) {
            d.dirty = false;
            var notices = (resp.data && resp.data.notices) || [];
            notify.success(gettext('The proxy re-read its lists.') + (notices.length ? ' ' + notices.join(' ') : ''));
        }, function (resp) { d.error = $scope.errorText(resp); });
    };

    // ------------------------------------------------ category filter (ADR-022)
    var DAY_IDS = ['mo', 'tu', 'we', 'th', 'fr', 'sa', 'su'];
    var NO_SAFESEARCH = {google: false, youtube: 'off', bing: false, duckduckgo: false, ecosia: false, brave: false};
    $scope.dayIds = DAY_IDS;
    $scope.dayNames = {mo: gettext('Mon'), tu: gettext('Tue'), we: gettext('Wed'), th: gettext('Thu'), fr: gettext('Fri'), sa: gettext('Sat'), su: gettext('Sun')};
    $scope.catalogs = {};

    // The catalog of one proxy server: categories grouped, indexed, variants by id.
    function loadCatalog(connName) {
        return $http.get(API + '/' + enc(connName) + '/catalog', {ignoreLoadingBar: true}).then(function (resp) {
            var info = resp.data || {};
            info.byId = {};
            (info.categories || []).forEach(function (c) {
                c.variantById = {};
                (c.variants || []).forEach(function (v) { c.variantById[v.id] = v; });
                c.defaultVariant = (c.variants || []).filter(function (v) { return v.default; })[0] || null;
                info.byId[c.id] = c;
            });
            info.grouped = (info.groups || []).map(function (g) {
                return {group: g, categories: (info.categories || []).filter(function (c) { return c.group === g.id; })};
            }).filter(function (g) { return g.categories.length; });
            $scope.catalogs[connName] = info;
            return info;
        });
    }

    // "Reload catalog state" in the filter tab: the new state, the admin's choices kept.
    $scope.refreshCatalog = function () {
        var d = $scope.detail;
        loadCatalog(d.conn.name).then(function (info) {
            if (d.filter) {
                d.filter.catalog = info;
            }
        }, fail);
    };

    // The profile that fits an instance's role.
    $scope.suggestedProfile = function (inst) {
        var role = String((inst && inst.role) || '').toLowerCase();
        if (/grundschul|primary/.test(role)) {
            return 'primary';
        }
        if (/student|schueler|schuler|pupil/.test(role)) {
            return 'students';
        }
        if (/teacher|lehrer/.test(role)) {
            return 'teachers';
        }
        if (/staff|verwaltung|admin|mitarbeit/.test(role)) {
            return 'staff';
        }
        if (/guest|gast/.test(role)) {
            return 'guests';
        }
        return null;
    };

    function scheduleForm(schedules) {
        var out = {};
        Object.keys(schedules || {}).forEach(function (c) {
            out[c] = schedules[c].map(function (w) {
                var days = {};
                (w.days || []).forEach(function (day) { days[day] = true; });
                return {days: days, start: w.start, end: w.end};
            });
        });
        return out;
    }

    // every category with variants gets its chosen one, else its default (so no select is empty)
    function withDefaults(catalog, chosen) {
        var out = {};
        ((catalog && catalog.categories) || []).forEach(function (c) {
            if (c.defaultVariant) {
                out[c.id] = c.defaultVariant.id;
            }
        });
        Object.keys(chosen || {}).forEach(function (k) { out[k] = chosen[k]; });
        return out;
    }

    function filterForm(view, catalog) {
        var settings = view.settings || {categories: [], variants: {}, schedules: {}, safesearch: NO_SAFESEARCH};
        var checked = {};
        (settings.categories || []).forEach(function (c) { checked[c] = true; });
        var open = {};
        // only groups with an active category start open (an empty filter: youth protection),
        // so the first screen shows what is switched on
        var anyOn = Object.keys(checked).some(function (k) { return checked[k]; });
        ((catalog && catalog.grouped) || []).forEach(function (g) {
            open[g.group.id] = anyOn ? g.categories.some(function (c) { return checked[c.id]; }) : g.group.id === 'youth';
        });
        return {
            view: view,
            catalog: catalog,
            checked: checked,
            variants: withDefaults(catalog, settings.variants),
            schedules: scheduleForm(settings.schedules),
            safesearch: angular.copy(settings.safesearch || NO_SAFESEARCH),
            ui: {query: '', open: open, info: {}},
            preview: null,
            lookup: {domain: '', result: null},
            stats: null,
            dirty: false
        };
    }

    function loadFilterTab(d) {
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name);
        $http.get(base + '/filter').then(function (resp) {
            var view = resp.data || {};
            return loadCatalog(d.conn.name).then(function (catalog) {
                d.loading = false;
                d.filter = filterForm(view, catalog);
            });
        }).then(null, function (resp) {
            d.loading = false;
            d.error = $scope.errorText(resp);
        });
    }

    // The settings the form describes, in the API's shape (categories in catalog order).
    function filterBody(f) {
        var cats = ((f.catalog && f.catalog.categories) || []).map(function (c) { return c.id; }).filter(function (id) { return f.checked[id]; });
        var schedules = {};
        var variants = {};
        cats.forEach(function (id) {
            var windows = (f.schedules[id] || []).map(function (w) {
                return {days: DAY_IDS.filter(function (day) { return w.days[day]; }), start: w.start, end: w.end};
            });
            if (windows.length) {
                schedules[id] = windows;
            }
        });
        Object.keys(f.variants || {}).forEach(function (id) {
            var cat = f.catalog && f.catalog.byId[id];
            // the default variant needs no entry; an unknown one is dropped
            if (cat && cat.variantById[f.variants[id]] && !cat.variantById[f.variants[id]].default) {
                variants[id] = f.variants[id];
            }
        });
        return {categories: cats, variants: variants, schedules: schedules, safesearch: angular.copy(f.safesearch)};
    }
    $scope.filterBody = filterBody;

    $scope.filterChanged = function () {
        $scope.detail.filter.dirty = true;
    };

    // ---- category list: search, groups, state
    $scope.catMatches = function (c) {
        var f = $scope.detail && $scope.detail.filter;
        var q = String((f && f.ui.query) || '').toLowerCase().trim();
        if (!q) {
            return true;
        }
        var text = [c.id, c.label, c.description, (c.examples || []).join(' ')];
        (c.variants || []).forEach(function (v) {
            text.push(v.label);
            (v.sources || []).forEach(function (s) { text.push(s.name); });
        });
        return text.join(' ').toLowerCase().indexOf(q) >= 0;
    };
    $scope.groupVisible = function (g) {
        return !!g && (g.categories || []).some($scope.catMatches);
    };
    $scope.groupOpen = function (g) {
        var f = $scope.detail && $scope.detail.filter;
        if (!f || !f.ui || !g || !g.group) {
            return false;
        }
        return !!(f.ui.query || f.ui.open[g.group.id]);
    };
    $scope.toggleGroup = function (g) {
        var f = $scope.detail.filter;
        f.ui.open[g.group.id] = !f.ui.open[g.group.id];
    };
    $scope.toggleInfo = function (c) {
        var f = $scope.detail.filter;
        f.ui.info[c.id] = !f.ui.info[c.id];
    };
    $scope.setAllOpen = function (on) {
        var f = $scope.detail.filter;
        ((f.catalog && f.catalog.grouped) || []).forEach(function (g) { f.ui.open[g.group.id] = !!on; });
    };
    // The zone the schedules are evaluated in (filter.json, else the server's setting).
    $scope.scheduleZone = function () {
        var f = $scope.detail && $scope.detail.filter;
        return (f && ((f.view && f.view.timezone) || (f.catalog && f.catalog.timezone))) || 'Europe/Berlin';
    };
    $scope.groupActive = function (g, f) {
        f = f || ($scope.detail && $scope.detail.filter);
        if (!g || !f) {
            return 0;
        }
        return (g.categories || []).filter(function (c) { return f.checked[c.id]; }).length;
    };
    // "all on" / "all off" of a group (the visible categories of a search only)
    $scope.setGroup = function (g, on) {
        var f = $scope.detail.filter;
        g.categories.filter($scope.catMatches).forEach(function (c) { f.checked[c.id] = !!on; });
        f.dirty = true;
    };
    // "why blocked?": the variants of a category that list the name, by their labels
    $scope.variantLabels = function (row) {
        var f = ($scope.detail && $scope.detail.filter) || {};
        if (!row) {
            return '';
        }
        var cat = f.catalog && f.catalog.byId[row.category];
        return (row.variants || []).map(function (v) {
            return (cat && cat.variantById[v] && cat.variantById[v].label) || v;
        }).join(', ');
    };
    $scope.catState = function (c, f) {
        f = f || ($scope.detail && $scope.detail.filter);
        if (!c || !f || !f.checked[c.id]) {
            return 'off';
        }
        return ((f.schedules || {})[c.id] || []).length ? 'scheduled' : 'on';
    };
    $scope.catStateText = function (state) {
        return {on: gettext('on'), off: gettext('off'), scheduled: gettext('time-controlled')}[state];
    };
    $scope.catStateClass = function (state) {
        return {on: 'success', off: 'default', scheduled: 'info'}[state];
    };
    $scope.variantOf = function (c, f) {
        f = f || ($scope.detail && $scope.detail.filter);
        if (!c) {
            return null;
        }
        return (f && c.variantById[(f.variants || {})[c.id]]) || c.defaultVariant;
    };
    $scope.variantChanged = function () {
        $scope.detail.filter.dirty = true;
    };

    // ---- profiles with a preview of their changes
    function profileDiff(f, profile) {
        var now = filterBody(f);
        var target = profile.categories || [];
        var labels = (f.catalog && f.catalog.byId) || {};
        var label = function (id) { return (labels[id] && labels[id].label) || id; };
        var safeNow = now.safesearch || {};
        var safeNew = profile.safesearch || {};
        return {
            on: target.filter(function (c) { return now.categories.indexOf(c) < 0; }).map(label),
            off: now.categories.filter(function (c) { return target.indexOf(c) < 0; }).map(label),
            variants: Object.keys(now.variants).filter(function (c) { return target.indexOf(c) >= 0; }).map(label),
            schedules: Object.keys(now.schedules).map(label),
            safesearch: Object.keys(safeNew).filter(function (k) { return safeNow[k] !== safeNew[k]; }).map(function (k) {
                return {key: k, from: safeNow[k], to: safeNew[k]};
            })
        };
    }
    $scope.profileDiff = profileDiff;
    $scope.previewProfile = function (id) {
        var f = $scope.detail.filter;
        var profile = ((f.catalog && f.catalog.profiles) || {})[id];
        if (profile) {
            f.preview = {id: id, profile: profile, diff: profileDiff(f, profile)};
        }
    };
    $scope.cancelPreview = function () {
        $scope.detail.filter.preview = null;
    };
    $scope.applyPreview = function () {
        var f = $scope.detail.filter;
        var profile = f.preview.profile;
        f.checked = {};
        (profile.categories || []).forEach(function (c) { f.checked[c] = true; });
        f.variants = withDefaults(f.catalog, profile.variants);
        f.schedules = {};
        f.safesearch = angular.copy(profile.safesearch || NO_SAFESEARCH);
        f.preview = null;
        f.dirty = true;
    };

    function safesearchOn(s) {
        return !!(s && (s.google || (s.youtube && s.youtube !== 'off') || s.bing || s.duckduckgo));
    }
    $scope.safesearchOn = safesearchOn;

    // SafeSearch on: "search engines without SafeSearch" is pre-selected (decision 6).
    $scope.safesearchChanged = function () {
        var f = $scope.detail.filter;
        f.dirty = true;
        if (safesearchOn(f.safesearch) && !f.checked.nosafesearch) {
            f.checked.nosafesearch = true;
            notify.warning(gettext('Search engines without SafeSearch are now blocked too (recommended). Uncheck the category if you do not want that.'));
        }
    };

    $scope.addWindow = function (catId) {
        var f = $scope.detail.filter;
        f.schedules[catId] = (f.schedules[catId] || []).concat([{days: {mo: true, tu: true, we: true, th: true, fr: true}, start: '07:45', end: '13:15'}]);
        f.dirty = true;
    };
    $scope.removeWindow = function (catId, index) {
        var f = $scope.detail.filter;
        f.schedules[catId].splice(index, 1);
        f.dirty = true;
    };

    function applyResult(data) {
        if (data.applied) {
            notify.success(gettext('Filter saved and active on the proxy.'));
        } else if (data.reason === 'not_running') {
            notify.warning(gettext('Filter saved. The instance is not running: it takes effect when it starts.'));
        } else if (data.reason === 'image') {
            notify.warning(gettext('Filter saved, but this instance runs an image without the category filter: it takes effect after "Update image".'));
        }
        if ((data.missing_sources || []).length) {
            notify.warning(gettext('Some chosen lists are not in the catalog yet; they are being downloaded (about two minutes):') + ' ' + data.missing_sources.join(', '));
        }
    }

    $scope.saveFilter = function () {
        var d = $scope.detail;
        var f = d.filter;
        d.error = null;
        f.busy = true;
        var url = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/filter';
        $http.put(url, filterBody(f)).then(function (resp) {
            f.busy = false;
            applyResult(resp.data || {});
            var ui = f.ui;
            d.filter = filterForm(resp.data, f.catalog);
            d.filter.ui = ui;
            $scope.loadServer(d.conn.name);
        }, function (resp) {
            f.busy = false;
            d.error = $scope.errorText(resp);
        });
    };

    $scope.catalogUpdate = function (connName) {
        post(API + '/' + enc(connName) + '/catalog/update').then(function () {
            notify.success(gettext('Catalog update started; it takes about a minute. Reload the catalog state afterwards.'));
            var info = $scope.catalogs[connName];
            if (info) {
                info.building = true;
            }
        }, fail);
    };

    // A server time: in the server's zone (with its name) where the browser can, else local.
    $scope.timeText = function (ts, tz) {
        if (!ts) {
            return '–';
        }
        if (tz) {
            try {
                return new Date(ts * 1000).toLocaleString('de-DE', {timeZone: tz, day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit'}) + ' (' + tz + ')';
            } catch (e) {
                // unknown zone in this browser: local time below
            }
        }
        var t = new Date(ts * 1000);
        var pad = function (n) { return (n < 10 ? '0' : '') + n; };
        return pad(t.getDate()) + '.' + pad(t.getMonth() + 1) + '.' + t.getFullYear() + ' ' + pad(t.getHours()) + ':' + pad(t.getMinutes());
    };

    // ---------------------------------------------- "why is X blocked?" and statistics
    $scope.lookupDomain = function () {
        var d = $scope.detail;
        var f = d.filter;
        f.lookup.result = null;
        f.lookup.error = null;
        if (!String(f.lookup.domain || '').trim()) {
            return;
        }
        var url = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/filter/lookup';
        $http.get(url, {params: {domain: String(f.lookup.domain).trim()}}).then(function (resp) {
            f.lookup.result = resp.data;
        }, function (resp) {
            f.lookup.error = $scope.errorText(resp);
        });
    };

    $scope.ruleText = function (rule) {
        var texts = {
            exception: gettext('allowed: exception of this instance'),
            protected: gettext('allowed: on the protected list (never blocked by a category)'),
            category: gettext('blocked: filter category'),
            catalog_unavailable: gettext('blocked: the catalog is missing or broken and a youth protection category is active (fail-closed)'),
            blocklist: gettext('blocked: own blocklist of this instance'),
            none: gettext('not blocked by the filter')
        };
        return texts[rule] || rule;
    };

    $scope.loadStats = function (days) {
        var d = $scope.detail;
        var f = d.filter;
        var url = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/filter/stats';
        $http.get(url, {params: {days: days || 30}}).then(function (resp) {
            var data = resp.data || {};
            var total = data.total || {};
            var labels = (f.catalog && f.catalog.byId) || {};
            var max = 0;
            Object.keys(total).forEach(function (k) { max = Math.max(max, total[k]); });
            f.stats = {
                days: data.days || [],
                bars: Object.keys(total).sort(function (a, b) { return total[b] - total[a]; }).map(function (k) {
                    return {id: k, label: (labels[k] && labels[k].label) || $scope.ruleText(k), count: total[k], width: max ? Math.round(100 * total[k] / max) : 0};
                })
            };
        }, function (resp) {
            d.error = $scope.errorText(resp);
        });
    };

    // ------------------------------------------------- the same settings on several instances
    // What an instance has now (from the overview's filter summary) against the settings.
    function bulkDiff(inst, settings) {
        var active = (inst.state && inst.state.filter && inst.state.filter.active) || [];
        return {
            on: settings.categories.filter(function (c) { return active.indexOf(c) < 0; }).length,
            off: active.filter(function (c) { return settings.categories.indexOf(c) < 0; }).length,
            now: active.length
        };
    }
    $scope.openBulk = function () {
        var d = $scope.detail;
        var settings = filterBody(d.filter);
        var rows = [];
        $scope.connections.forEach(function (conn) {
            ((($scope.servers[conn.name] || {}).instances) || []).forEach(function (inst) {
                rows.push({conn: conn, inst: inst, diff: bulkDiff(inst, settings), selected: conn.name === d.conn.name && inst.name === d.inst.name});
            });
        });
        var catalog = d.filter.catalog;
        $scope.bulk = {
            settings: settings,
            summary: (catalog.grouped || []).map(function (g) {
                return {group: g.group, items: g.categories.filter(function (c) { return settings.categories.indexOf(c.id) >= 0; }).map(function (c) {
                    var v = settings.variants[c.id] && c.variantById[settings.variants[c.id]];
                    return {label: c.label, variant: v ? v.label : '', scheduled: !!settings.schedules[c.id]};
                })};
            }).filter(function (g) { return g.items.length; }),
            rows: rows,
            role: d.inst.role,
            query: '',
            results: null
        };
    };
    $scope.closeBulk = function () { $scope.bulk = null; };
    $scope.bulkRowVisible = function (r) {
        var q = String(($scope.bulk && $scope.bulk.query) || '').toLowerCase().trim();
        if (!r || !r.inst || !r.conn) {
            return false;
        }
        return !q || [r.inst.name, r.inst.school, r.inst.role, r.conn.display_name].join(' ').toLowerCase().indexOf(q) >= 0;
    };
    $scope.bulkSelectRole = function () {
        var b = $scope.bulk;
        b.rows.forEach(function (r) { r.selected = r.inst.role === b.role; });
    };
    $scope.bulkSelectVisible = function (on) {
        $scope.bulk.rows.filter($scope.bulkRowVisible).forEach(function (r) { r.selected = !!on; });
    };
    $scope.bulkSelected = function () {
        return (($scope.bulk && $scope.bulk.rows) || []).filter(function (r) { return r.selected; }).length;
    };
    $scope.runBulk = function () {
        var b = $scope.bulk;
        var targets = b.rows.filter(function (r) { return r.selected; }).map(function (r) {
            return {conn: r.conn.name, name: r.inst.name};
        });
        if (!targets.length) {
            return;
        }
        b.busy = true;
        b.error = null;
        post(API + '/filter/bulk', {targets: targets, settings: b.settings}).then(function (resp) {
            b.busy = false;
            b.results = (resp.data && resp.data.results) || [];
            var failed = b.results.filter(function (r) { return !r.ok; }).length;
            if (failed) {
                notify.warning(gettext('Not applied everywhere, see the list.'));
            } else {
                notify.success(gettext('Applied to every chosen instance.'));
            }
            $scope.connections.forEach(function (c) { $scope.loadServer(c.name); });
        }, function (resp) {
            b.busy = false;
            b.error = $scope.errorText(resp);
        });
    };
    $scope.bulkResultText = function (r) {
        if (!r) {
            return '';
        }
        if (!r.ok) {
            return (r.message || r.error || '') + (r.detail ? ' ' + (typeof r.detail === 'string' ? r.detail : angular.toJson(r.detail)) : '');
        }
        if (r.applied) {
            return gettext('active');
        }
        return r.reason === 'image' ? gettext('saved, image without the filter') : gettext('saved, instance not running');
    };

    // ------------------------------------------------- overview "filter per school / group"
    // Per instance: the active categories by group (labels from its server's catalog).
    function overviewGroups(conn, flt) {
        var catalog = $scope.catalogs[conn.name];
        if (!catalog || !flt || !flt.active) {
            return [];
        }
        return (catalog.grouped || []).map(function (g) {
            var items = g.categories.filter(function (c) { return flt.active.indexOf(c.id) >= 0; }).map(function (c) {
                var v = flt.variants && flt.variants[c.id] && c.variantById[flt.variants[c.id]];
                return {label: c.label, variant: v ? v.label : '', scheduled: (flt.scheduled || []).indexOf(c.id) >= 0};
            });
            return {group: g.group, items: items, total: g.categories.length};
        }).filter(function (g) { return g.items.length; });
    }
    $scope.overviewGroups = overviewGroups;
    $scope.openFilterOverview = function () {
        var rows = [];
        $scope.connections.forEach(function (conn) {
            ((($scope.servers[conn.name] || {}).instances) || []).forEach(function (inst) {
                rows.push({conn: conn, inst: inst, filter: (inst.state && inst.state.filter) || null});
            });
        });
        rows.sort(function (a, b) {
            var s = schoolOrder(a.inst.school, b.inst.school);
            return s || (a.inst.role < b.inst.role ? -1 : (a.inst.role > b.inst.role ? 1 : 0));
        });
        $scope.filterOverview = {rows: rows};
        var fill = function () {
            rows.forEach(function (row) { row.groups = overviewGroups(row.conn, row.filter); });
        };
        fill();
        $scope.connections.forEach(function (conn) {
            loadCatalog(conn.name).then(fill, function () { return null; });
        });
    };
    $scope.closeFilterOverview = function () { $scope.filterOverview = null; };
    $scope.openFilterFromOverview = function (row) {
        $scope.filterOverview = null;
        $scope.openDetail(row.conn, row.inst, 'filter');
    };

    $scope.filterText = function (inst) {
        var flt = inst && inst.state && inst.state.filter;
        if (!flt) {
            return '–';
        }
        if (!flt.configured) {
            return gettext('not set up');
        }
        return flt.categories + ' ' + gettext('categories');
    };
    $scope.filterProblemText = function (problem) {
        var texts = {
            catalog_missing_fail_closed: gettext('No catalog: requests are refused (youth protection fails closed). Update the catalog.'),
            catalog_missing: gettext('No catalog: the categories do not work yet. Update the catalog.'),
            catalog_old: gettext('The catalog is older than 7 days: check the nightly update.'),
            safesearch_unresolved: gettext('SafeSearch is on, but the SafeSearch address of a search engine is unknown: that search engine is blocked until it can be resolved.'),
            image_without_filter: gettext('Filter configured, but the image of this instance cannot filter: nothing is blocked by categories. Update the image (Container actions → Update image).'),
            catalog_lists_old: gettext('Some lists could not be updated for more than 7 days; the last good version is in use. See the catalog state.'),
            broken: gettext('filter.json on the proxy host is damaged: requests are refused. Save the filter again.')
        };
        return texts[problem] || problem;
    };

    // ------------------------------------------------- own categories and sources of a server
    $scope.openOwn = function (conn) {
        $scope.own = {conn: conn, data: null, newCat: {id: 'own_', label: '', description: ''}, newSrc: {id: 'own-', name: '', url: 'https://', format: 'domains', category: '', license: '', min_entries: 10, max_mb: 50}, edit: null, errors: {}};
        $scope.loadOwn();
        loadCatalog(conn.name).then(null, function () { return null; });
    };
    $scope.closeOwn = function () { $scope.own = null; };
    $scope.loadOwn = function () {
        var o = $scope.own;
        $http.get(API + '/' + enc(o.conn.name) + '/catalog/custom').then(function (resp) {
            o.data = resp.data;
        }, function (resp) { o.error = $scope.errorText(resp); });
    };
    $scope.addOwn = function (kind) {
        var o = $scope.own;
        o.error = null;
        o.errors = {};
        var body = kind === 'categories' ? o.newCat : o.newSrc;
        post(API + '/' + enc(o.conn.name) + '/catalog/custom/' + kind, body).then(function () {
            notify.success(kind === 'categories' ? gettext('Own category created.') : gettext('Own source added; the catalog is updated in the background.'));
            if (kind === 'categories') {
                o.newCat = {id: 'own_', label: '', description: ''};
            } else {
                o.newSrc = {id: 'own-', name: '', url: 'https://', format: 'domains', category: '', license: '', min_entries: 10, max_mb: 50};
            }
            $scope.loadOwn();
            loadCatalog(o.conn.name).then(null, function () { return null; });
        }, function (resp) {
            o.errors = fieldErrors(resp);
            o.error = $scope.errorText(resp);
        });
    };
    $scope.removeOwn = function (kind, id) {
        var o = $scope.own;
        messagebox.show({text: gettext('Remove it? Instances that use an own category ignore it from then on.'), positive: gettext('Remove'), negative: gettext('Cancel')}).then(function () {
            del(API + '/' + enc(o.conn.name) + '/catalog/custom/' + kind + '/' + enc(id)).then(function () {
                $scope.loadOwn();
                loadCatalog(o.conn.name).then(null, function () { return null; });
            }, function (resp) { o.error = $scope.errorText(resp); });
        });
    };
    $scope.editOwnDomains = function (cat) {
        var o = $scope.own;
        $http.get(API + '/' + enc(o.conn.name) + '/catalog/custom/categories/' + enc(cat.id) + '/domains').then(function (resp) {
            o.edit = {id: cat.id, label: cat.label, text: (resp.data.domains || []).join('\n')};
        }, function (resp) { o.error = $scope.errorText(resp); });
    };
    $scope.saveOwnDomains = function () {
        var o = $scope.own;
        var domains = String(o.edit.text || '').split(/[\s,]+/).filter(function (x) { return x; });
        $http.put(API + '/' + enc(o.conn.name) + '/catalog/custom/categories/' + enc(o.edit.id) + '/domains', {domains: domains}).then(function (resp) {
            notify.success(gettext('List saved; effective within about a minute on every instance that uses it.'));
            o.edit = null;
            $scope.loadOwn();
            return resp;
        }, function (resp) { o.error = $scope.errorText(resp); });
    };

    // ------------------------------------- set up a new proxy host (D0-D2, ADR-021)
    $scope.site = null;
    $http.get(API + '/site', {ignoreLoadingBar: true}).then(function (resp) {
        $scope.site = resp.data;
    }, function () {
        $scope.site = null;
    });

    var poller = null;
    function stopPolling() {
        if (poller) {
            $interval.cancel(poller);
            poller = null;
        }
    }
    $scope.$on('$destroy', stopPolling);

    // Progress of a background job (setup or keytab), polled every 2 s until it ends.
    function watchJob(holder, jobId, done) {
        stopPolling();
        holder.jobId = jobId;
        var poll = function () {
            $http.get(API + '/jobs/' + enc(jobId), {ignoreLoadingBar: true}).then(function (resp) {
                holder.job = resp.data;
                if (resp.data.status !== 'running') {
                    stopPolling();
                    if (done) {
                        done(resp.data);
                    }
                }
            }, function (resp) {
                stopPolling();
                holder.error = $scope.errorText(resp);
            });
        };
        poll();
        poller = $interval(poll, 2000);
    }

    // A job keeps running when the page is reloaded or the tab closed: find it again.
    $scope.loadJobs = function () {
        $http.get(API + '/jobs', {ignoreLoadingBar: true}).then(function (resp) {
            $scope.runningJobs = resp.data.filter(function (j) { return j.status === 'running'; });
        }, function () {
            $scope.runningJobs = [];
        });
    };

    $scope.showJob = function (jobId) {
        $scope.jobView = {jobId: jobId};
        watchJob($scope.jobView, jobId, function () {
            $scope.loadJobs();
            $scope.load();
        });
    };
    $scope.closeJob = function () {
        stopPolling();
        $scope.jobView = null;
    };

    // 409 "busy" names the job that holds the host: show its progress instead of an error.
    function attachBusy(holder, resp) {
        var data = (resp && resp.data) || {};
        if (resp && resp.status === 409 && data.error === 'busy' && data.job) {
            holder.error = $scope.errorText(resp);
            watchJob(holder, data.job);
            return true;
        }
        return false;
    }

    $scope.stepClass = function (status) {
        return {ok: 'success', warning: 'warning', failed: 'danger', running: 'info', skipped: 'default', not_run: 'default', pending: 'default'}[status] || 'default';
    };
    $scope.stepText = function (status) {
        var texts = {
            ok: gettext('done'),
            warning: gettext('done, with warnings'),
            failed: gettext('failed'),
            running: gettext('running'),
            skipped: gettext('skipped'),
            not_run: gettext('not run'),
            pending: gettext('waiting')
        };
        return texts[status] || status;
    };

    $scope.openWizard = function () {
        $scope.wizard = {
            step: 'input',
            data: {school: ($scope.site && $scope.site.schools && $scope.site.schools[0]) || 'default-school', user: 'root', keytab: true},
            errors: {}
        };
    };
    $scope.closeWizard = function () {
        stopPolling();
        if ($scope.wizard) {
            $scope.wizard.data.password = '';
            $scope.wizard.data.sudo_password = '';
        }
        $scope.wizard = null;
    };

    // Any change of school, host or address invalidates the precheck and the host key.
    $scope.wizardInputChanged = function () {
        var w = $scope.wizard;
        w.precheck = null;
        w.hostkey = null;
        w.confirmed = false;
    };
    $scope.wizardNameTouched = function () {
        $scope.wizard.nameTouched = true;
    };

    // The connection name follows the host name until the admin changes it.
    $scope.wizardFqdnChanged = function () {
        $scope.wizardInputChanged();
        var w = $scope.wizard;
        var short = String(w.data.fqdn || '').split('.')[0].toLowerCase();
        if (!w.nameTouched) {
            w.data.name = short;
        }
    };

    $scope.wizardPrecheck = function () {
        var w = $scope.wizard;
        w.error = null;
        w.precheck = null;
        w.hostkey = null;
        w.confirmed = false;
        w.busy = true;
        $http.post(API + '/setup/precheck', {school: w.data.school, fqdn: w.data.fqdn, ip: w.data.ip, name: w.data.name}).then(function (resp) {
            w.busy = false;
            w.precheck = resp.data;
        }, function (resp) {
            w.busy = false;
            w.error = $scope.errorText(resp);
        });
    };

    $scope.wizardHostkey = function () {
        var w = $scope.wizard;
        w.error = null;
        w.confirmed = false;
        w.busy = true;
        $http.post(API + '/setup/hostkey', {ip: w.data.ip}).then(function (resp) {
            w.busy = false;
            w.hostkey = resp.data;
        }, function (resp) {
            w.busy = false;
            w.error = $scope.errorText(resp);
        });
    };

    $scope.wizardStart = function () {
        var w = $scope.wizard;
        w.error = null;
        if (!w.data.password) {
            w.error = gettext('The SSH password is missing.');
            return;
        }
        var body = angular.copy(w.data);
        body.fingerprint = w.hostkey.fingerprint;
        // the passwords leave the browser once, with this request
        w.data.password = '';
        w.data.sudo_password = '';
        w.busy = true;
        $http.post(API + '/setup/start', body).then(function (resp) {
            w.busy = false;
            w.step = 'run';
            watchJob(w, resp.data.job, function (job) {
                if (job.status === 'ok') {
                    notify.success(gettext('The proxy server is set up and connected.'));
                    $scope.load();
                }
            });
        }, function (resp) {
            w.busy = false;
            if (attachBusy(w, resp)) {
                w.step = 'run';
                return;
            }
            w.error = $scope.errorText(resp);
            if (resp.data && resp.data.precheck) {
                w.precheck = resp.data.precheck;
            }
        });
    };

    $scope.wizardCreateInstance = function () {
        var w = $scope.wizard;
        var conn = w.job && w.job.result && w.job.result.connection;
        var school = w.data.school;
        $scope.closeWizard();
        $scope.createInstance(conn, school);
    };

    // D2 on an existing connection: (re)create the keytab, send it, restart the instances.
    $scope.openKeytab = function (conn) {
        $scope.keytabForm = {conn: conn, fqdn: conn.fqdn || '', dropOld: false, errors: {}};
    };
    $scope.closeKeytab = function () {
        stopPolling();
        $scope.keytabForm = null;
    };
    $scope.startKeytab = function () {
        var k = $scope.keytabForm;
        k.error = null;
        k.precheck = null;
        k.busy = true;
        post(API + '/' + enc(k.conn.name) + '/keytab', {fqdn: k.fqdn, drop_old_key: !!k.dropOld}).then(function (resp) {
            k.busy = false;
            watchJob(k, resp.data.job, function (job) {
                $scope.loadServer(k.conn.name);
                if (job.status === 'ok') {
                    notify.success(gettext('Keytab delivered, instances restarted.'));
                }
            });
        }, function (resp) {
            k.busy = false;
            if (!attachBusy(k, resp)) {
                k.error = $scope.errorText(resp);
                // FQDN not this connection's proxy, outside the domain, no PTR, SPN conflict
                k.precheck = (resp.data && resp.data.precheck) || null;
            }
        });
    };

    $scope.load();
    $scope.loadJobs();
});
