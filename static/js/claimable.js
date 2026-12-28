var rawDataIsLoading = false
var lastData = null

// Whether the commodities set as the base commodity of a settlement of the player are hidden, kept in the browser
// between visits.
var hideOwned = localStorage.getItem('claimable_hide_owned') === 'true'

// Raw data updating: the search is heavier than the other lists, so it is refreshed less often.
var minUpdateDelay = 300000 // Minimum delay between updates (in ms).
var lastRawUpdateTime = new Date()

var LOWER_YIELD_NOTE = 'A lower yield is only shown when fewer than 3 locations with a higher one were found.'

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

// The tag telling which search found the location for the commodity: near the castle, near the player or both.
function nearTag(location) {
    var near = location['near'] || []
    var castle = near.indexOf('castle') !== -1
    var player = near.indexOf('player') !== -1
    if (castle && player) {
        return ' <span class="near-tag near-both" title="Among the nearest to your castle and to you">Near both</span>'
    }
    if (castle) {
        return ' <span class="near-tag near-castle" title="Among the nearest to your castle">Near castle</span>'
    }
    if (player) {
        return ' <span class="near-tag near-player" title="Among the nearest to you">Near you</span>'
    }
    return ''
}

// The tag telling whether the land type of the location has the highest yield of the commodity.
function yieldTag(commodity, location) {
    if (location['is_best_yield']) {
        return ' <span class="yield-tag best-yield" title="No land type has a higher yield of this commodity">Highest yield</span>'
    }
    return ' <span class="yield-tag lower-yield" title="Not enough claimable locations with a higher yield were found">' +
        'Lower yield, highest is ' + formatAmount(commodity['best_yield']) + '</span>'
}

function locationRow(commodity, location) {
    var name = escapeHtml(location['land_type_name'] || 'Land type ' + location['land_type_id'])
    return '<tr class="location-row" data-commodity="' + commodity['id'] + '">' +
        '<td><img src="' + escapeHtml(location['sprite']) + '" class="sprite" alt=""/> ' + name + nearTag(location) + '</td>' +
        '<td>' + formatAmount(location['base_yield']) + yieldTag(commodity, location) + '</td>' +
        '<td class="castle-column">' + distanceText(location['distance_castle']) + '</td>' +
        '<td>' + distanceText(location['distance_player']) + '</td>' +
        '<td>' + moment(location['last_scanned']).fromNow() + '</td>' +
        '<td>' + location['latitude'] + ',' + location['longitude'] +
        ' <a target="_blank" href="' + mapLink(location['latitude'], location['longitude']) + '">View on Map</a></td>' +
        '</tr>'
}

// The km searched around each center for the commodity: "22 km of the castle and 50 km of you".
function searchedText(data, commodity) {
    var names = {'castle': 'the castle', 'player': 'you'}
    return data['centers'].map(function (center) {
        return commodity['search_km'][center] + ' km of ' + names[center]
    }).join(' and ')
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
            'No claimable location scanned within ' + searchedText(data, commodity) + '.</td></tr>')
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
    if (!data['centers'].length) {
        $('#resultcount').text('No castle known for this player and no position of the player either.')
        return
    }
    var castle = data['castle']
    if (castle && data['centers'].indexOf('player') !== -1) {
        $('#resultcount').html('The nearest claimable locations with the highest yield to ' +
            escapeHtml(castle['name']) + ' Castle (' + distanceText(castle['distance_player']) + ' from you) ' +
            'and to your current position, at least 2 tiles away from your settlements. ' + LOWER_YIELD_NOTE + ' ' +
            '<a target="_blank" href="' + mapLink(castle['latitude'], castle['longitude']) + '">View the castle on the map</a>')
    } else if (castle) {
        $('#resultcount').html('The nearest claimable locations with the highest yield to ' +
            escapeHtml(castle['name']) + ' Castle, at least 2 tiles away from your settlements (your position is not ' +
            'known). ' + LOWER_YIELD_NOTE + ' ' +
            '<a target="_blank" href="' + mapLink(castle['latitude'], castle['longitude']) + '">View the castle on the map</a>')
    } else {
        $('#resultcount').text('No castle known for this player: the nearest claimable locations with the highest yield to your ' +
            'current position, at least 2 tiles away from your settlements. ' + LOWER_YIELD_NOTE)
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
