var rawDataIsLoading = false
var refreshPending = false

// Gentle states shown: done, notdone, unknown. Kept in the browser between visits.
var allGentleStates = ['done', 'notdone', 'unknown']
var gentleStatesStoreKey = 'herds_gentle_states'
var gentleStates = loadGentleStates()

function loadGentleStates() {
  try {
    var stored = JSON.parse(localStorage.getItem(gentleStatesStoreKey))
    if (Array.isArray(stored)) {
      return stored.filter(function (state) {
        return allGentleStates.indexOf(state) !== -1
      })
    }
  } catch (e) {
    // Unreadable value: fall back to every state.
  }
  return allGentleStates.slice()
}

function saveGentleStates() {
  localStorage.setItem(gentleStatesStoreKey, JSON.stringify(gentleStates))
}

function updateFilterButtons() {
  $('.herd-filter').each(function () {
    $(this).toggleClass('inactive', gentleStates.indexOf($(this).data('state')) === -1)
  })
}

function toggleGentleState(state) {
  var index = gentleStates.indexOf(state)
  if (index === -1) {
    gentleStates.push(state)
  } else {
    gentleStates.splice(index, 1)
  }
  saveGentleStates()
  updateFilterButtons()
  applyFilter()
  if (index === -1) {
    // Selected again: the herds of that state are not loaded, fetch them now.
    refreshHerds()
  }
}

function refreshHerds() {
  if (rawDataIsLoading) {
    // The running request uses the previous filters: fetch again once it is over.
    refreshPending = true
    return
  }
  loadRawData().done(function (result) {
    showHerds(result)
  })
}

// Raw data updating
var minUpdateDelay = 30000 // Minimum delay between updates (in ms).
var lastRawUpdateTime = new Date()

function showHerds(data) {
  $('#myTable tbody > tr').remove();
  console.log("fetch herds");
  if (data != null){
    console.log("got data no position");
    let herds = data['herds'].sort(function(a, b) {
      if (b['distance'] > 0) {
        return a['distance'] - b['distance'];
    } else {
      return b['last_scanned'] - a['last_scanned'];
    }
    });
    $.each( herds, function( key, val ) {
      let name = val['name'];
      let class_string = 'my-new-list';

      let districtStr = '(ID: ' +val['district_id'] + ')';

      let distance = val['distance'];
      let distance_unit = " m";
      if (distance > 1000) {
        distance = distance / 1000;
        distance = +distance.toFixed(1);
        distance_unit = " km";
      }
      let distance_str = distance + distance_unit;

      let actions_known = val['actions_known'];
      let actions = val['actions'];
      let gentle_done = actions['gentle_done'];
      let excavate_done = actions['excavate_done'];

      let gentleClass = 'unknown';
      let gentle_str = "";
      if (actions_known) {
          if (gentle_done) {
              gentle_str = "Gentle done";
              gentleClass = 'done';
          } else {
              gentle_str = "Gentle not done";
              gentleClass = 'notdone';
          }
      } else {
          gentle_str = "Gentle unknown";
      }

      let imgSrc = val['sprite'];

      $( "<tr/>", {
        "class": class_string,
        "actiontype": gentleClass,
        html: "<td> \
                    <img src='" + imgSrc + "' class='sprite'/> " + name + " \
                </td><td class='" + gentleClass + "'> \
                    " + gentle_str + " \
                </td><td> \
                    " + moment(val['last_scanned']).format('YYYY-MM-DD HH:mm') + " \
                </td><td> \
                    " + districtStr + " \
                </td><td> \
                    " + distance_str + " \
                </td><td> \
                    " + val['latitude'] + "," + val['longitude'] + " <a target=\"_blank\" href=\""+mapLink(val['latitude'], val['longitude'])+"\">View on Map</a> \
                </td>"
      }).appendTo( "tbody" );
    });
    applyFilter();
  }
  $("#loader_placeholder").hide();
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
    return decodeURIComponent(results[2].replace(/\+/g, ' ').replace('_', ' ').replace('%27', "'"))
}

function loadRawData() {
    $("#loader_placeholder").show();
    var playeridparam = getParameterByName('playerid')
    return $.ajax({
        url: 'raw_herds',
        type: 'post',
        data: {
            'playerid': playeridparam,
            'gentle_states': gentleStates.join(',')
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
            if (refreshPending) {
                refreshPending = false
                refreshHerds()
            }
        }
    })
}

function updateHerds() {
    lastRawUpdateTime = new Date()
    loadRawData().done(function (result) {
        // Parse result on success.
        showHerds(result)
    }).always(function () {
        // Only queue next request when previous is over.
        // Minimum delay of minUpdateDelay.
        var diff = new Date() - lastRawUpdateTime
        var delay = Math.max(minUpdateDelay - diff, 1) // Don't go below 1.

        // Don't use interval.
        window.setTimeout(updateHerds, delay)
    })
}


/*
 * Document ready
 */
$(document).ready(function () {
  updateFilterButtons()
  $('.herd-filter').on('click', function () {
    toggleGentleState($(this).data('state'))
  })

  loadRawData().done(function (result) {
    showHerds(result)
    window.setTimeout(updateHerds, minUpdateDelay)
    window.setInterval(updateLabelDiffTime, 1000)
  })

})

function applyFilter(){
  var td, td_col, resultcount, donecount, notdonecount, unknowncount;
  var classes = [];

  resultcount = 0;
  donecount = 0;
  notdonecount = 0;
  unknowncount = 0;

  $("#myTable tbody tr").each(function () {
    var row = $(this).eq(0);
    row.toggle(gentleStates.indexOf(row.attr('actiontype')) !== -1);
    if (!row.is(":visible")) {
        return;
    }
    resultcount += 1;
    if (row.attr('actiontype') == 'unknown') {
        unknowncount += 1;
    }
    if (row.attr('actiontype') == 'done') {
        donecount += 1;
    }
    if (row.attr('actiontype') == 'notdone') {
        notdonecount += 1;
    }
  });
  $("span[id='resultcount']").text(resultcount + " Herds found. (" + donecount + " gentled, " + notdonecount + " not gentled yet, " + unknowncount + " unknown)");
}


function lpad(str, len, padstr) {
    return Array(Math.max(len - String(str).length + 1, 0)).join(padstr) + str
}

function getTimeUntil(time) {
    var now = Date.now()
    var tdiff = time - now

    var sec = Math.floor((tdiff / 1000) % 60)
    var min = Math.floor((tdiff / 1000 / 60) % 60)
    var hour = Math.floor((tdiff / (1000 * 60 * 60)) % 24)

    return {
        'total': tdiff,
        'hour': hour,
        'min': min,
        'sec': sec,
        'now': now,
        'ttime': time
    }
}

var updateLabelDiffTime = function () {
    $('.label-countdown').each(function (index, element) {
        var disappearsAt = getTimeUntil(parseInt(element.getAttribute('disappears-at')))

        var hours = disappearsAt.hour
        var minutes = disappearsAt.min
        var seconds = disappearsAt.sec
        var timestring = ''

        if (disappearsAt.ttime < disappearsAt.now) {
            timestring = '(expired)'
        } else {
            timestring = lpad(hours, 2, 0) + ':' + lpad(minutes, 2, 0) + ':' + lpad(seconds, 2, 0)
        }

        $(element).text(timestring)
    })
}
