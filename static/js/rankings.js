var rawDataIsLoading = false
var editable = false

// The areas collapsed by the user, by uuid: their descendants are hidden. Kept while the page is open.
var collapsed = {}

// Raw data updating
var minUpdateDelay = 60000 // Minimum delay between updates (in ms).
var lastRawUpdateTime = new Date()

var TYPE_LABELS = {world: 'World', continent: 'Continent', country: 'Country', region: 'Region'}

function escapeHtml(text) {
    return $('<div/>').text(text == null ? '' : String(text)).html()
}

// The areas as a tree: the world, its continents, their countries and their regions, each level by name. Countries
// and regions whose continent or country is unknown go under an 'Other' node of their level.
function buildTree(areas) {
    var byType = {world: [], continent: [], country: [], region: []}
    $.each(areas, function (i, area) {
        byType[area['area_type']].push(area)
    })
    function children(list, key, parentId) {
        return list.filter(function (area) {
            return area[key] === parentId
        })
    }
    function orphans(list, key, parents) {
        var ids = parents.map(function (parent) {
            return parent['area_id']
        })
        return list.filter(function (area) {
            return ids.indexOf(area[key]) === -1
        })
    }

    var rows = []
    function add(area, level, parentUuids) {
        rows.push({area: area, level: level, parents: parentUuids})
        return parentUuids.concat([area['uuid']])
    }
    function addRegions(regions, level, parents) {
        $.each(regions, function (i, region) {
            add(region, level, parents)
        })
    }
    function addCountries(countries, level, parents) {
        $.each(countries, function (i, country) {
            var countryParents = add(country, level, parents)
            addRegions(children(byType.region, 'country_id', country['area_id']), level + 1, countryParents)
        })
    }

    var world = byType.world[0] || {uuid: 'world_0', area_type: 'world', area_id: 0, name: 'World', track: false}
    var worldParents = add(world, 0, [])
    $.each(byType.continent, function (i, continent) {
        var continentParents = add(continent, 1, worldParents)
        addCountries(children(byType.country, 'continent_id', continent['area_id']), 2, continentParents)
    })
    var otherCountries = orphans(byType.country, 'continent_id', byType.continent)
    var otherRegions = orphans(byType.region, 'country_id', byType.country)
    if (otherCountries.length || otherRegions.length) {
        var other = {uuid: 'other', area_type: 'other', name: 'Other', virtual: true}
        var otherParents = add(other, 1, worldParents)
        addCountries(otherCountries, 2, otherParents)
        addRegions(otherRegions, 2, otherParents)
    }
    return rows
}

function pulledText(area) {
    if (!area['ranking_updated']) {
        return area['track'] ? 'Waiting for the next pull' : ''
    }
    return moment(area['ranking_updated']).format('YYYY-MM-DD HH:mm') + ' (' + moment(area['ranking_updated']).fromNow() + ')'
}

function showAreas(data) {
    $('#myTable tbody > tr').remove()
    if (data == null) {
        return
    }
    editable = !!data['editable']
    var rows = buildTree(data['areas'])
    var hasChildren = {}
    $.each(rows, function (i, row) {
        if (row.parents.length) {
            hasChildren[row.parents[row.parents.length - 1]] = true
        }
    })
    var counts = {continent: 0, country: 0, region: 0, tracked: 0}
    $.each(rows, function (i, row) {
        var area = row.area
        if (area['area_type'] in counts) {
            counts[area['area_type']] += 1
        }
        if (area['track']) {
            counts.tracked += 1
        }
        var toggle = hasChildren[area['uuid']]
            ? '<button type="button" class="toggle" title="Show or hide what it contains"></button>'
            : '<span class="toggle-space"></span>'
        var track = ''
        if (area['area_type'] === 'world') {
            // The world ranking is always tracked.
            track = '<input type="checkbox" class="track always" checked disabled title="The world ranking is always tracked">'
        } else if (!area['virtual']) {
            track = '<input type="checkbox" class="track"' + (area['track'] ? ' checked' : '') + (editable ? '' : ' disabled') + '>'
        }
        $('<tr/>', {
            'class': 'area level-' + row.level + ' ' + area['area_type'],
            'data-uuid': area['uuid'],
            'data-parents': row.parents.join(' '),
            html: '<td class="area-name" style="padding-left: ' + (12 + row.level * 28) + 'px">' + toggle + ' ' +
                escapeHtml(area['name']) + '</td>' +
                '<td>' + (TYPE_LABELS[area['area_type']] || '') + '</td>' +
                '<td>' + escapeHtml(area['code']) + '</td>' +
                '<td class="track-cell">' + track + '</td>' +
                '<td class="pulled">' + pulledText(area) + '</td>'
        }).appendTo('#myTable tbody')
    })
    applyCollapsed()
    $('#resultcount').text(counts.continent + ' continents, ' + counts.country + ' countries and ' + counts.region +
        ' regions, ' + counts.tracked + ' tracked.')
    if (!data['areas'].length) {
        $('#resultcount').text('No areas yet: fetch the continents, countries and regions.')
    }
}

// Hide the rows below a collapsed area, and mark the collapsed areas.
function applyCollapsed() {
    $('#myTable tbody tr').each(function () {
        var row = $(this)
        var parents = (row.attr('data-parents') || '').split(' ').filter(Boolean)
        var hidden = parents.some(function (uuid) {
            return collapsed[uuid]
        })
        row.toggle(!hidden)
        row.find('.toggle').toggleClass('collapsed', !!collapsed[row.attr('data-uuid')])
    })
}

function setTrack(row, checkbox) {
    var track = checkbox.prop('checked')
    checkbox.prop('disabled', true)
    $.ajax({
        url: 'rankings_track',
        type: 'post',
        data: {'uuid': row.attr('data-uuid'), 'track': track ? 'true' : 'false'},
        dataType: 'json'
    }).done(function (result) {
        checkbox.prop('checked', result['track'])
        if (result['track'] && !row.find('.pulled').text()) {
            row.find('.pulled').text('Waiting for the next pull')
        }
    }).fail(function (xhr) {
        checkbox.prop('checked', !track)
        var error = xhr.responseJSON && xhr.responseJSON['error']
        window.alert('Could not change the tracking: ' + (error || xhr.statusText))
    }).always(function () {
        checkbox.prop('disabled', !editable || checkbox.hasClass('always'))
    })
}

function fetchAreas() {
    var button = $('#fetch-areas').prop('disabled', true)
    $('#fetchresult').text('Fetching the continents, countries and regions...')
    $.ajax({
        url: 'rankings_refresh',
        type: 'post',
        dataType: 'json'
    }).done(function (result) {
        var counts = result['counts']
        $('#fetchresult').text('Fetched ' + counts['continent'] + ' continents, ' + counts['country'] + ' countries and ' +
            counts['region'] + ' regions, ' + result['new'] + ' new.')
        updateAreas()
    }).fail(function (xhr) {
        var error = xhr.responseJSON && xhr.responseJSON['error']
        $('#fetchresult').text('Fetching failed: ' + (error || xhr.statusText))
    }).always(function () {
        button.prop('disabled', !editable)
    })
}

function loadRawData() {
    $('#loader_placeholder').show()
    return $.ajax({
        url: 'raw_rankings',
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

function updateAreas() {
    return loadRawData().done(function (result) {
        showAreas(result)
    })
}

function updateLoop() {
    lastRawUpdateTime = new Date()
    updateAreas().always(function () {
    // Only queue next request when previous is over, with a minimum delay of minUpdateDelay.
        var diff = new Date() - lastRawUpdateTime
        window.setTimeout(updateLoop, Math.max(minUpdateDelay - diff, 1))
    })
}

/*
 * Document ready
 */
$(document).ready(function () {
    $('#fetch-areas').on('click', fetchAreas)
    $('#expand-all').on('click', function () {
        collapsed = {}
        applyCollapsed()
    })
    $('#collapse-all').on('click', function () {
        collapsed = {}
        $('#myTable tbody tr.level-1').each(function () {
            collapsed[$(this).attr('data-uuid')] = true
        })
        applyCollapsed()
    })
    $('#myTable').on('click', '.toggle', function () {
        var uuid = $(this).closest('tr').attr('data-uuid')
        collapsed[uuid] = !collapsed[uuid]
        applyCollapsed()
    })
    $('#myTable').on('change', '.track', function () {
        setTrack($(this).closest('tr'), $(this))
    })
    updateLoop()
})
