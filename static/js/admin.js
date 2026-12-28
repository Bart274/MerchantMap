var rawDataIsLoading = false

function escapeHtml(text) {
    return $('<div/>').text(text == null ? '' : String(text)).html()
}

function showMessage(text, isError) {
    $('#message').text(text).toggleClass('error', !!isError)
}

function showUsers(users) {
    $('#myTable tbody > tr').remove()
    $.each(users, function (index, user) {
        var name = user['username'] || 'Unknown'
        var row = $('<tr/>', {
            html: '<td class="player"><a href="./?playerid=' + encodeURIComponent(user['uuid']) +
                '" title="Map of this player">' + escapeHtml(name) + '</a><br/><span class="call-title">' +
                escapeHtml(user['call_title']) + '</span></td>' +
                '<td>' + escapeHtml(user['uuid']) + '</td>' +
                '<td>' + escapeHtml(user['settlements']) + '</td>' +
                '<td title="' + escapeHtml(moment(user['last_scanned']).format('YYYY-MM-DD HH:mm')) + '">' +
                escapeHtml(moment(user['last_scanned']).fromNow()) + '</td>' +
                '<td>' + escapeHtml(user['last_ip']) + '</td>' +
                '<td><button type="button" class="delete">Delete</button></td>'
        })
        row.find('.delete').on('click', function () {
            deleteUser(user['uuid'], name, $(this))
        })
        row.appendTo('#myTable tbody')
    })
    $('#resultcount').text(users.length + ' Users found.')
}

function errorText(xhr) {
    return (xhr.responseJSON && xhr.responseJSON['error']) || 'The server did not answer as expected (' + xhr.status + ').'
}

function loadUsers() {
    if (rawDataIsLoading) {
        return
    }
    rawDataIsLoading = true
    $('#loader_placeholder').show()
    $.ajax({url: 'raw_admin', type: 'post', dataType: 'json'}).done(function (result) {
        showUsers(result['users'])
    }).fail(function (xhr) {
        showMessage(errorText(xhr), true)
    }).always(function () {
        rawDataIsLoading = false
        $('#loader_placeholder').hide()
    })
}

function deleteUser(uuid, name, button) {
    if (!window.confirm('Delete ' + name + ' (' + uuid + ')?\n\n' + $('#deletenote').text())) {
        return
    }
    button.prop('disabled', true)
    // jQuery sends X-Requested-With, without which the server refuses to delete.
    $.ajax({url: 'admin_delete', type: 'post', data: {'uuid': uuid}, dataType: 'json'}).done(function () {
        showMessage(name + ' (' + uuid + ') is deleted.')
        loadUsers()
    }).fail(function (xhr) {
        button.prop('disabled', false)
        showMessage(errorText(xhr), true)
    })
}

$(document).ready(loadUsers)
