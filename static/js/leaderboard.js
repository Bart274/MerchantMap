var rawDataIsLoading = false
var lastData = null

// The column sorted by (a tracked area uuid, or 'username') and its direction, and whether the players without any
// position are hidden, kept in the browser between visits. Positions sort from the first, missing ones last.
var sortKey = localStorage.getItem('leaderboard_sort') || null
var sortAscending = localStorage.getItem('leaderboard_sort_ascending') !== 'false'
var rankedOnly = localStorage.getItem('leaderboard_ranked_only') === 'true'

var TYPE_LABELS = {world: 'World', continent: 'Continent', country: 'Country', region: 'Region'}

// Raw data updating
var minUpdateDelay = 60000 // Minimum delay between updates (in ms).
var lastRawUpdateTime = new Date()

function escapeHtml(text) {
    return $('<div/>').text(text == null ? '' : String(text)).html()
}

function sortValue(player, key) {
    if (key === 'username') {
        return player['username'] ? String(player['username']).toLowerCase() : null
    }
    var position = player['positions'][key]
    return position ? position['rank'] : null
}

// Missing values last whatever the direction; ties by the best position anywhere, then by name.
function comparePlayers(a, b) {
    var valueA = sortValue(a, sortKey)
    var valueB = sortValue(b, sortKey)
    if (valueA == null || valueB == null) {
        if (valueA == null && valueB == null) {
            return String(a['username']).localeCompare(String(b['username']))
        }
        return valueA == null ? 1 : -1
    }
    var order = valueA < valueB ? -1 : (valueA > valueB ? 1 : 0)
    if (order === 0) {
        return bestRank(a) - bestRank(b) || String(a['username']).localeCompare(String(b['username']))
    }
    return sortAscending ? order : -order
}

function bestRank(player) {
    var best = Infinity
    $.each(player['positions'], function (uuid, position) {
        best = Math.min(best, position['rank'])
    })
    return best
}

function setSort(key) {
    if (key === sortKey) {
        sortAscending = !sortAscending
    } else {
        sortKey = key
        sortAscending = true
    }
    localStorage.setItem('leaderboard_sort', sortKey)
    localStorage.setItem('leaderboard_sort_ascending', sortAscending)
    showPlayers(lastData)
}

function toggleRankedOnly() {
    rankedOnly = !rankedOnly
    localStorage.setItem('leaderboard_ranked_only', rankedOnly)
    showPlayers(lastData)
}

function showHeader(areas) {
    var header = $('#myTable thead tr').empty()
    header.append('<th class="position-number">#</th>')
    header.append('<th data-sort="username">Player</th>')
    $.each(areas, function (i, area) {
        $('<th/>', {
            'data-sort': area['uuid'],
            'class': 'area-column ' + area['area_type'],
            html: escapeHtml(area['name']) + '<br/><span class="area-type">' + (TYPE_LABELS[area['area_type']] || '') + '</span>'
        }).appendTo(header)
    })
    header.find('th[data-sort]').each(function () {
        var active = $(this).data('sort') === sortKey
        $(this).toggleClass('sorted', active)
            .toggleClass('ascending', active && sortAscending)
            .toggleClass('descending', active && !sortAscending)
    })
}

function positionCell(position) {
    if (!position) {
        return '<td class="no-position"></td>'
    }
    var className = 'position'
    if (position['rank'] <= 3) {
        className += ' top-' + position['rank']
    }
    return '<td class="' + className + '" title="Might ' + position['might'] + '">' + position['rank'] + '</td>'
}

function showPlayers(data) {
    $('#myTable tbody > tr').remove()
    if (data == null) {
        return
    }
    lastData = data
    var areas = data['areas']
    var areaUuids = areas.map(function (area) {
        return area['uuid']
    })
    if (sortKey !== 'username' && areaUuids.indexOf(sortKey) === -1) {
        // The sorted area is no longer tracked: sort by the first tracked area, else by name.
        sortKey = areaUuids.length ? areaUuids[0] : 'username'
        sortAscending = true
    }
    showHeader(areas)
    $('#ranked-only').toggleClass('active', rankedOnly)

    var playerid = getParameterByName('playerid')
    var players = data['players'].filter(function (player) {
        return !rankedOnly || Object.keys(player['positions']).length > 0
    }).sort(comparePlayers)
    $.each(players, function (index, player) {
        var cells = '<td class="position-number">' + (index + 1) + '</td>' +
            '<td class="player"><a href="./?playerid=' + encodeURIComponent(player['uuid']) + '" title="Map of this player">' +
            escapeHtml(player['username'] || 'Unknown') + '</a>' +
            (player['call_title'] ? '<br/><span class="call-title">' + escapeHtml(player['call_title']) + '</span>' : '') + '</td>'
        $.each(areas, function (i, area) {
            cells += positionCell(player['positions'][area['uuid']])
        })
        $('<tr/>', {
            'class': 'my-new-list' + (playerid && String(player['uuid']) === playerid ? ' me' : ''),
            html: cells
        }).appendTo('#myTable tbody')
    })

    var ranked = data['players'].filter(function (player) {
        return Object.keys(player['positions']).length > 0
    }).length
    $('#resultcount').text(players.length + ' Players shown, ' + ranked + ' of the ' + data['players'].length +
        ' players in a tracked ranking.')
    if (!areas.length) {
        $('#resultcount').text('No ranking is tracked yet: track some on the rankings page.')
    }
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

function loadRawData() {
    $('#loader_placeholder').show()
    return $.ajax({
        url: 'raw_leaderboard',
        type: 'post',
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
            $('#loader_placeholder').hide()
        }
    })
}

function updatePlayers() {
    lastRawUpdateTime = new Date()
    loadRawData().done(function (result) {
        showPlayers(result)
    }).always(function () {
    // Only queue next request when previous is over, with a minimum delay of minUpdateDelay.
        var diff = new Date() - lastRawUpdateTime
        window.setTimeout(updatePlayers, Math.max(minUpdateDelay - diff, 1))
    })
}

/*
 * Document ready
 */
$(document).ready(function () {
    $('#myTable').on('click', 'th[data-sort]', function () {
        setSort($(this).data('sort'))
    })
    $('#ranked-only').on('click', toggleRankedOnly)
    updatePlayers()
})
