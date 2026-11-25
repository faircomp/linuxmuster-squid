// SPDX-FileCopyrightText: Kevin Stenzel
// SPDX-License-Identifier: GPL-3.0-or-later
angular.module('lmn.squid').config(function ($routeProvider) {
    $routeProvider.when('/view/lmn/squid', {
        templateUrl: '/lmn_squid:resources/partial/index.html',
        controller: 'LMNSquidIndexController'
    });
    $routeProvider.when('/view/lmn/squid-activity', {
        templateUrl: '/lmn_squid:resources/partial/activity.html',
        controller: 'LMNSquidActivityController',
        // the page lives in the query string (?group=…, ?user=…&day=…): no reload on a change
        reloadOnSearch: false
    });
});
