// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
// ES5 on purpose (no arrow functions, template strings, let/const, classes): the package build
// concatenates the sources without babel. webui/build_plugin.py refuses ES2015 syntax.
angular.module('lmn.squid').controller('LMNSquidIndexController', function ($scope, $http, $window, $interval, messagebox, pageTitle, gettext, notify) {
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

    $scope.connections = [];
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
    $scope.closeDetail = function () { $scope.detail = null; };

    function enc(value) {
        return encodeURIComponent(value);
    }

    // A readable sentence per field instead of the API's pattern ("must match ^[A-Za-z0-9]...").
    function fieldHint(field) {
        var hints = {
            name: gettext('Lower-case letters, digits and hyphens, at most 32 characters.'),
            url: gettext('Must be https://<address>:<port> (plain http only for 127.0.0.1).'),
            token: gettext('The token has 16 to 512 characters without spaces.'),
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
            unreachable: gettext('The proxy server is not reachable.'),
            timeout: gettext('The proxy server did not answer in time.'),
            fingerprint: gettext('The certificate of the proxy server does not match the pinned fingerprint. Nothing was sent.'),
            tls: gettext('TLS connection failed.'),
            auth: gettext('The proxy server refused the token.'),
            unknown_connection: gettext('Unknown connection.'),
            invalid: gettext('Invalid input.'),
            precheck: gettext('The precheck failed, see the list.'),
            hostkey: gettext('The host key is not (or no longer) confirmed: fetch it again and confirm it.'),
            busy: gettext('A job for this target is already running.')
        };
        var text = kinds[data.error];
        if (data.error === 'precheck' || data.error === 'hostkey' || data.error === 'busy') {
            return text;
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
            errors[data.field] = fieldHint(data.field) || gettext('Invalid input.');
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
            $scope.connections = resp.data;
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
    }
    $scope.rebuildGroups = rebuildGroups;
    $scope.$watch('filter', rebuildGroups, true);

    $scope.schools = function () {
        var seen = {};
        $scope.connections.forEach(function (conn) {
            conn.schools.forEach(function (s) { seen[s] = true; });
            var server = $scope.servers[conn.name];
            ((server && server.instances) || []).forEach(function (i) { seen[i.school] = true; });
        });
        return Object.keys(seen).sort(schoolOrder);
    };

    $scope.serverVisible = function (conn) {
        if ($scope.filter.server && $scope.filter.server !== conn.name) {
            return false;
        }
        if (!$scope.filter.school || conn.schools.indexOf($scope.filter.school) >= 0) {
            return true;
        }
        var server = $scope.servers[conn.name];
        return ((server && server.instances) || []).some(function (i) { return i.school === $scope.filter.school; });
    };

    $scope.instanceVisible = function (inst) {
        return !$scope.filter.school || inst.school === $scope.filter.school;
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
        var s = inst.state;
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
            $http.post(API + '/' + enc(conn.name) + '/' + op).then(function (resp) {
                $scope.servers[conn.name].busy = false;
                var data = resp.data || {};
                // reconcile names its failures; update-all reports per instance
                var failed = data.failed || (data.results || []).filter(function (r) {
                    return r.error || r.failed_image;
                }).map(function (r) { return r.name; });
                if (failed.length) {
                    notify.warning(gettext('Failed instances:') + ' ' + failed.join(', '));
                } else {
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
        $scope.connForm = {mode: 'edit', data: data, errors: {}};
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
        if ((form.mode === 'add' || token) && !TOKEN_RE.test(token)) {
            errors.token = fieldHint('token');
        }
        var fp = (d.fingerprint || '').replace(/[\s:]/g, '').toLowerCase();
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
            schools: form.data.schools || ''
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
        messagebox.show({
            text: gettext('Remove the connection to this proxy server? The server and its instances are not changed.'),
            positive: gettext('Remove connection'),
            negative: gettext('Cancel')
        }).then(function () {
            $http.delete(API + '/connections/' + enc(conn.name)).then(function () {
                delete $scope.servers[conn.name];
                $scope.load();
            }, fail);
        });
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
        $http.delete(url).then(function () {
            notify.success(gettext('Instance deleted.'));
            $scope.loadServer(d.conn.name);
        }, fail);
    };

    $scope.action = function (conn, inst, action) {
        var run = function () {
            inst.busy = true;
            var url = API + '/' + enc(conn.name) + '/instances/' + enc(inst.name) + '/' + action;
            $http.post(url, action === 'update' ? {} : undefined).then(function (resp) {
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

    // ------------------------------------------- details: status, logs, lists
    $scope.openDetail = function (conn, inst, tab) {
        $scope.detail = {conn: conn, inst: inst, tab: tab || 'status', logQuery: {tail: 200, grep: ''}, newDomain: ''};
        $scope.loadTab($scope.detail.tab);
    };

    $scope.loadTab = function (tab) {
        var d = $scope.detail;
        d.tab = tab;
        d.error = null;
        d.data = null;
        d.loading = true;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name);
        var done = function (resp) { d.loading = false; d.data = resp.data || {}; };
        var failed = function (resp) { d.loading = false; d.error = $scope.errorText(resp); };
        if (tab === 'status') {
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
        }, function (resp) {
            d.error = $scope.errorText(resp) + ' ' + gettext('Enter a domain such as example.org.');
        });
    };

    $scope.removeDomain = function (domain) {
        var d = $scope.detail;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        $http.delete(base + '/' + enc(domain)).then(function (resp) {
            d.data = resp.data;
            d.dirty = true;
        }, function (resp) { d.error = $scope.errorText(resp); });
    };

    $scope.reloadList = function () {
        var d = $scope.detail;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        $http.post(base + '/reload').then(function (resp) {
            d.dirty = false;
            var notices = (resp.data && resp.data.notices) || [];
            notify.success(gettext('The proxy re-read its lists.') + (notices.length ? ' ' + notices.join(' ') : ''));
        }, function (resp) { d.error = $scope.errorText(resp); });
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
        $scope.keytabForm = {conn: conn, fqdn: conn.fqdn || '', errors: {}};
    };
    $scope.closeKeytab = function () {
        stopPolling();
        $scope.keytabForm = null;
    };
    $scope.startKeytab = function () {
        var k = $scope.keytabForm;
        k.error = null;
        k.busy = true;
        $http.post(API + '/' + enc(k.conn.name) + '/keytab', {fqdn: k.fqdn}).then(function (resp) {
            k.busy = false;
            watchJob(k, resp.data.job, function (job) {
                $scope.loadServer(k.conn.name);
                if (job.status === 'ok') {
                    notify.success(gettext('Keytab delivered, instances restarted.'));
                }
            });
        }, function (resp) {
            k.busy = false;
            k.error = $scope.errorText(resp);
        });
    };

    $scope.load();
});
