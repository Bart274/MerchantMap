var rawDataIsLoading = false
var lastData = null

// Whether the commodities set as the base commodity of a settlement of the player are hidden, kept in the browser
// between visits.
var hideOwned = localStorage.getItem('claimable_hide_owned') === 'true'

// Raw data updating: the search is heavier than the other lists, so it is refreshed less often.
var minUpdateDelay = 300000 // Minimum delay between updates (in ms).
var lastRawUpdateTime = new Date()

function escapeHtml(text) {
    return $('<div/>').text(text == null ? '' : String(text)).html()
}

// A yield with at most two decimals: 1.38, 0.6, 4.
function formatAmount(value) {
    return value == null ? '' : String(+Number(value).toFixed(2))
}

function distanceText(distance) {
    if (distance == null) {
        return '?'
    }
    if (distance > 1000) {
        return +(distance / 1000).toFixed(1) + ' km'
    }
    return Math.round(distance) + ' m'
}

function getParameterByName(name, url) {
    if (!url) {
        url = window.location.search
    }
    name = name.replace(/[[\]]/g, '\\$&')
    var regex = new RegExp('[?&]' + name + '(=([^&#]*)|&|#|$)')
    var results = regex.exec(url)
    if (!results) {
        return null
    }
    if (!results[2]) {
        return ''
    }
    return decodeURIComponent(results[2].replace(/\+/g, ' '))
}

// Link to the map centered on the coordinates, with the playerid of this page.
function mapLink(lat, lng) {
    var params = new URLSearchParams()
    var playerid = getParameterByName('playerid')
    if (playerid) {
        params.set('playerid', playerid)
    }
    params.set('lat', lat)
    params.set('lon', lng)
    return './?' + params.toString()
}

function locationRow(commodity, location) {
    var name = escapeHtml(location['land_type_name'] || 'Land type ' + location['land_type_id'])
    return '<tr class="location-row" data-commodity="' + commodity['id'] + '">' +
        '<td><img src="' + escapeHtml(location['sprite']) + '" class="sprite" alt=""/> ' + name + '</td>' +
        '<td>' + formatAmount(location['base_yield']) + '</td>' +
        '<td class="castle-column">' + distanceText(location['distance_castle']) + '</td>' +
        '<td>' + distanceText(location['distance_player']) + '</td>' +
        '<td>' + moment(location['last_scanned']).fromNow() + '</td>' +
        '<td>' + location['latitude'] + ',' + location['longitude'] +
        ' <a target="_blank" href="' + mapLink(location['latitude'], location['longitude']) + '">View on Map</a></td>' +
        '</tr>'
}

function commodityRows(data, commodity) {
    // Without a castle its distance column is hidden: one column less to span.
    var columns = data['castle'] ? 6 : 5
    var owned = commodity['owned']
        ? ' <span class="owned-mark" title="The base commodity of one of your settlements">Owned</span>' : ''
    var rows = ['<tr class="commodity-row' + (commodity['owned'] ? ' owned' : '') + '" data-commodity="' +
        commodity['id'] + '"><th colspan="' + columns + '">' + escapeHtml(commodity['name']) +
        ' <span class="commodity-type">' + escapeHtml(commodity['type_name']) + '</span>' + owned + '</th></tr>']
    if (!commodity['locations'].length) {
        rows.push('<tr class="location-row empty" data-commodity="' + commodity['id'] + '"><td colspan="' + columns + '">' +
            'No claimable location scanned within ' + (commodity['search_km'] || data['search_km']) + ' km of ' +
            (data['castle'] ? 'the castle' : 'you') + '.</td></tr>')
    }
    commodity['locations'].forEach(function (location) {
        rows.push(locationRow(commodity, location))
    })
    return rows.join('')
}

function applyFilter() {
    $('#hide-owned').text(hideOwned ? 'Show owned commodities' : 'Hide owned commodities').toggleClass('active', hideOwned)
    if (lastData == null || !lastData['commodities']) {
        return
    }
    var ownedIds = {}
    lastData['commodities'].forEach(function (commodity) {
        if (commodity['owned']) {
            ownedIds[commodity['id']] = true
        }
    })
    $('#myTable tbody tr').each(function () {
        $(this).toggle(!(hideOwned && ownedIds[$(this).data('commodity')]))
    })
}

function showClaimable(data) {
    $('#myTable tbody > tr').remove()
    $('#loader_placeholder').hide()
    if (data == null) {
        return
    }
    lastData = data
    if (!data['player_id']) {
        $('#resultcount').text('Open this page from the settlements page of a player.')
        return
    }
    $('body').toggleClass('no-castle', !data['castle'])
    if (!data['center']) {
        $('#resultcount').text('No castle known for this player and no position of the player either.')
        return
    }
    var castle = data['castle']
    if (castle) {
        $('#resultcount').html('The nearest claimable locations to ' +
            escapeHtml(castle['name']) + ' Castle (' + distanceText(castle['distance_player']) + ' from you), ' +
            'at least 2 tiles away from your settlements. ' +
            '<a target="_blank" href="' + mapLink(castle['latitude'], castle['longitude']) + '">View the castle on the map</a>')
    } else {
        $('#resultcount').text('No castle known for this player: the nearest claimable locations to your current ' +
            'position, at least 2 tiles away from your settlements.')
    }
    $('#myTable tbody').html(data['commodities'].map(function (commodity) {
        return commodityRows(data, commodity)
    }).join(''))
    applyFilter()
}

function loadRawData() {
    $('#loader_placeholder').show()
    return $.ajax({
        url: 'raw_claimable',
        type: 'post',
        data: {
            'playerid': getParameterByName('playerid')
        },
        dataType: 'json',
        beforeSend: function () {
            if (rawDataIsLoading) {
                return false
            } else {
                rawDataIsLoading = true
            }
        },
        complete: function () {
            rawDataIsLoading = false
        }
    })
}

function updateClaimable() {
    lastRawUpdateTime = new Date()
    loadRawData().done(function (result) {
        showClaimable(result)
    }).always(function () {
        // Only queue next request when previous is over, with a minimum delay of minUpdateDelay.
        var diff = new Date() - lastRawUpdateTime
        window.setTimeout(updateClaimable, Math.max(minUpdateDelay - diff, 1))
    })
}

/*
 * Document ready
 */
$(document).ready(function () {
    $('#hide-owned').on('click', function () {
        hideOwned = !hideOwned
        localStorage.setItem('claimable_hide_owned', hideOwned)
        applyFilter()
    })
    applyFilter()
    updateClaimable()
})
