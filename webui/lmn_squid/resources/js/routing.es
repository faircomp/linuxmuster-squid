// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
angular.module('lmn.squid').config(function ($routeProvider) {
    $routeProvider.when('/view/lmn/squid', {
        templateUrl: '/lmn_squid:resources/partial/index.html',
        controller: 'LMNSquidIndexController'
    });
});
