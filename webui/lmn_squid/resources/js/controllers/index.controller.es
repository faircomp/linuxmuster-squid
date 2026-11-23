// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
// ES5 on purpose (no arrow functions, template strings, let/const, classes): the package build
// concatenates the sources without babel. webui/build-plugin.py refuses ES2015 syntax.
angular.module('lmn.squid').controller('LMNSquidIndexController', function ($scope, $http, messagebox, pageTitle, gettext, notify) {
    'use strict';
    pageTitle.set(gettext('Squid proxy'));

    var API = '/api/lmn/squid';
    var NAME_FIELDS = ['school', 'role'];
    var TEXT_FIELDS = ['ad_group', 'internet_group', 'realm', 'visible_hostname', 'school_subnets', 'keytab_secret', 'image'];
    var NUMBER_FIELDS = ['http_port', 'cache_size_mb', 'log_retention_days', 'krb5_clockskew_seconds'];

    $scope.connections = [];
    $scope.servers = {};
    $scope.filter = {server: '', school: ''};
    $scope.loaded = false;
    $scope.connForm = null;
    $scope.instForm = null;
    $scope.detail = null;

    function enc(value) {
        return encodeURIComponent(value);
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
            invalid: gettext('Invalid input.')
        };
        var text = kinds[data.error];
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
        if (detail && typeof detail !== 'string') {
            detail = angular.isArray(detail) ? detail.map(function (d) { return d.msg || angular.toJson(d); }).join('; ') : angular.toJson(detail);
        }
        return text + (detail ? ' ' + detail : (data.message ? ' ' + data.message : ''));
    };

    function fail(resp) {
        notify.error($scope.errorText(resp));
    }

    // FastAPI 422 details -> {field: message}
    function fieldErrors(resp) {
        var errors = {};
        var data = (resp && resp.data) || {};
        if (data.field) {
            errors[data.field] = data.message;
        }
        if (angular.isArray(data.detail)) {
            data.detail.forEach(function (d) {
                var loc = d.loc || [];
                errors[loc[loc.length - 1] || '_'] = d.msg;
            });
        }
        return errors;
    }

    // ------------------------------------------------------------ servers
    $scope.load = function () {
        $http.get(API + '/connections').then(function (resp) {
            $scope.connections = resp.data;
            $scope.loaded = true;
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
        $http.get(API + '/' + enc(name) + '/overview', {ignoreLoadingBar: true}).then(function (resp) {
            server.loading = false;
            server.error = null;
            server.version = resp.data.version;
            server.instances = resp.data.instances;
        }, function (resp) {
            server.loading = false;
            server.error = $scope.errorText(resp);
            server.instances = [];
        });
    };

    $scope.schools = function () {
        var seen = {};
        $scope.connections.forEach(function (conn) {
            conn.schools.forEach(function (s) { seen[s] = true; });
            var server = $scope.servers[conn.name];
            ((server && server.instances) || []).forEach(function (i) { seen[i.school] = true; });
        });
        return Object.keys(seen).sort();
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

    $scope.stateText = function (inst) {
        var s = inst.state;
        if (!s) {
            return '?';
        }
        if (!s.exists) {
            return gettext('no container');
        }
        return (s.running ? gettext('running') : gettext('stopped')) + (s.health ? ' (' + s.health + ')' : '');
    };

    $scope.serverOp = function (conn, op) {
        var text = op === 'update-all' ?
            gettext('Update every instance of this server to the maintained image? Each instance rolls back on its own if it does not come up.') :
            gettext('Re-apply every instance definition of this server?');
        messagebox.show({text: text, positive: gettext('Run'), negative: gettext('Cancel')}).then(function () {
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

    $scope.saveConnection = function () {
        var form = $scope.connForm;
        var body = {
            name: form.data.name,
            display_name: form.data.display_name,
            url: form.data.url,
            token: form.data.token || '',
            fingerprint: form.data.fingerprint || '',
            schools: form.data.schools || ''
        };
        var req = form.mode === 'add' ?
            $http.post(API + '/connections', body) :
            $http.put(API + '/connections/' + enc(form.data.name), body);
        req.then(function () {
            notify.success(gettext('Connection saved.'));
            $scope.connForm = null;
            $scope.load();
        }, function (resp) {
            form.errors = fieldErrors(resp);
            fail(resp);
        });
    };

    $scope.removeConnection = function (conn) {
        messagebox.show({
            text: gettext('Remove the connection to this proxy server? The server and its instances are not changed.'),
            positive: gettext('Remove'),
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
        });
    }

    $scope.placeholder = function (field) {
        var schema = $scope.instForm && $scope.instForm.schema;
        var prop = schema && schema.properties && schema.properties[field];
        return (prop && prop.default !== undefined && prop.default !== null) ? String(prop.default) : '';
    };

    $scope.createInstance = function (connName) {
        var target = connName || ($scope.connections[0] && $scope.connections[0].name);
        if (!target) {
            return;
        }
        $scope.instForm = {mode: 'create', conn: target, data: {access_log_enabled: true}, errors: {}};
        $scope.changeTarget();
    };

    $scope.changeTarget = function () {
        var form = $scope.instForm;
        withSchema(form.conn, function (schema) { form.schema = schema; });
    };

    $scope.editInstance = function (conn, inst) {
        var data = angular.copy(inst);
        delete data.state;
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

    $scope.saveInstance = function () {
        var form = $scope.instForm;
        var body = instanceBody(form);
        var base = API + '/' + enc(form.conn) + '/instances';
        if (form.mode === 'edit' && Object.keys(body).length === 0) {
            $scope.instForm = null;
            return;
        }
        form.busy = true;
        var req = form.mode === 'create' ? $http.post(base, body) : $http.patch(base + '/' + enc(form.data.name), body);
        req.then(function () {
            notify.success(gettext('Instance saved.'));
            var conn = form.conn;
            $scope.instForm = null;
            $scope.loadServer(conn);
        }, function (resp) {
            form.busy = false;
            form.errors = fieldErrors(resp);
            fail(resp);
        });
    };

    $scope.deleteInstance = function (conn, inst) {
        var keep = {logs: false};
        $scope.deleteDialog = {conn: conn, inst: inst, keep: keep};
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
            });
        };
        if (action === 'stop' || action === 'rollback' || action === 'update') {
            var texts = {
                stop: gettext('Stop this proxy instance? Its clients lose web access.'),
                rollback: gettext('Roll this instance back to its previous image?'),
                update: gettext('Update this instance to the maintained image? It rolls back if it does not come up.')
            };
            messagebox.show({text: texts[action], positive: gettext('Run'), negative: gettext('Cancel')}).then(run);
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
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name);
        var done = function (resp) { d.data = resp.data; };
        var failed = function (resp) { d.error = $scope.errorText(resp); };
        d.data = null;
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
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        $http.post(base, {domain: d.newDomain}).then(function (resp) {
            d.data = resp.data;
            d.newDomain = '';
            d.dirty = true;
        }, fail);
    };

    $scope.removeDomain = function (domain) {
        var d = $scope.detail;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        $http.delete(base + '/' + enc(domain)).then(function (resp) {
            d.data = resp.data;
            d.dirty = true;
        }, fail);
    };

    $scope.reloadList = function () {
        var d = $scope.detail;
        var base = API + '/' + enc(d.conn.name) + '/instances/' + enc(d.inst.name) + '/' + d.tab;
        $http.post(base + '/reload').then(function (resp) {
            d.dirty = false;
            var notices = (resp.data && resp.data.notices) || [];
            notify.success(gettext('The proxy re-read its lists.') + (notices.length ? ' ' + notices.join(' ') : ''));
        }, fail);
    };

    $scope.load();
});
