var rawDataIsLoading = false
var refreshPending = false

// Excavation states shown: done, notdone, unknown. Kept in the browser between visits.
var allExcavateStates = ['done', 'notdone', 'unknown']
var excavateStatesStoreKey = 'ruines_excavate_states'
var excavateStates = loadExcavateStates()

function loadExcavateStates() {
  try {
    var stored = JSON.parse(localStorage.getItem(excavateStatesStoreKey))
    if (Array.isArray(stored)) {
      return stored.filter(function (state) {
        return allExcavateStates.indexOf(state) !== -1
      })
    }
  } catch (e) {
    // Unreadable value: fall back to every state.
  }
  return allExcavateStates.slice()
}

function saveExcavateStates() {
  localStorage.setItem(excavateStatesStoreKey, JSON.stringify(excavateStates))
}

function updateFilterButtons() {
  $('.ruine-filter').each(function () {
    $(this).toggleClass('inactive', excavateStates.indexOf($(this).data('state')) === -1)
  })
}

function toggleExcavateState(state) {
  var index = excavateStates.indexOf(state)
  if (index === -1) {
    excavateStates.push(state)
  } else {
    excavateStates.splice(index, 1)
  }
  saveExcavateStates()
  updateFilterButtons()
  applyFilter()
  if (index === -1) {
    // Selected again: the ruines of that state are not loaded, fetch them now.
    refreshRuines()
  }
}

function refreshRuines() {
  if (rawDataIsLoading) {
    // The running request uses the previous filters: fetch again once it is over.
    refreshPending = true
    return
  }
  loadRawData().done(function (result) {
    showRuines(result)
  })
}

// Raw data updating
var minUpdateDelay = 30000 // Minimum delay between updates (in ms).
var lastRawUpdateTime = new Date()

function showRuines(data) {
  $('#myTable tbody > tr').remove();
  console.log("fetch ruines");
  if (data != null){
    console.log("got data no position");
    let ruines = data['ruines'].sort(function(a, b) {
      if (b['distance'] > 0) {
        return a['distance'] - b['distance'];
    } else {
      return b['last_scanned'] - a['last_scanned'];
    }
    });
    $.each( ruines, function( key, val ) {
      let name = val['name'];
      let class_string = 'my-new-list';

      let districtStr = '(ID: ' +val['district_id'] + ')';
      if (val['district_name']) {
          districtStr = val['district_name'] + ' ' + districtStr;
      }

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
          if (excavate_done) {
              gentle_str = "Excavation done";
              gentleClass = 'done';
          } else {
              gentle_str = "Excavation not done";
              gentleClass = 'notdone';
          }
      } else {
          gentle_str = "Excavation unknown";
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
        url: 'raw_ruines',
        type: 'post',
        data: {
            'playerid': playeridparam,
            'excavate_states': excavateStates.join(',')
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
                refreshRuines()
            }
        }
    })
}

function updateRuines() {
    lastRawUpdateTime = new Date()
    loadRawData().done(function (result) {
        // Parse result on success.
        showRuines(result)
    }).always(function () {
        // Only queue next request when previous is over.
        // Minimum delay of minUpdateDelay.
        var diff = new Date() - lastRawUpdateTime
        var delay = Math.max(minUpdateDelay - diff, 1) // Don't go below 1.

        // Don't use interval.
        window.setTimeout(updateRuines, delay)
    })
}


/*
 * Document ready
 */
$(document).ready(function () {
  updateFilterButtons()
  $('.ruine-filter').on('click', function () {
    toggleExcavateState($(this).data('state'))
  })

  loadRawData().done(function (result) {
    showRuines(result)
    window.setTimeout(updateRuines, minUpdateDelay)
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
    row.toggle(excavateStates.indexOf(row.attr('actiontype')) !== -1);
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
  $("span[id='resultcount']").text(resultcount + " Ruines found. (" + donecount + " excavated, " + notdonecount + " not excavated yet, " + unknowncount + " unknown)");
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
