function downloadText(filename, text, type) {
  var blob = new Blob([text], {type: type});
  var url = URL.createObjectURL(blob);
  var link = document.createElement('a');
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(url);
}

function payableFilesFrom(fileList) {
  var chosen = [];
  if (!fileList) {
    return chosen;
  }
  for (var i = 0; i < fileList.length; i++) {
    var file = fileList[i];
    var isEmail = file.type === 'message/rfc822' || /\.eml$/i.test(file.name);
    var isPdf = file.type === 'application/pdf' || /\.pdf$/i.test(file.name);
    if (isEmail || isPdf) {
      chosen.push(file);
    }
  }
  return chosen;
}

function assignPayableFiles(files) {
  var input = document.getElementById('payable-files');
  if (!input || !files.length || typeof DataTransfer === 'undefined') {
    return;
  }
  var transfer = new DataTransfer();
  for (var i = 0; i < files.length; i++) {
    transfer.items.add(files[i]);
  }
  input.files = transfer.files;
  $(input).trigger('change');
}

$(document).ready(function () {
  var $zone = $('.uploadFile');
  var dragDepth = 0;

  $('#payable-files').on('change', function () {
    var files = this.files;
    var label = 'Upload or drop emails or PDFs';
    if (files && files.length === 1) {
      label = files[0].name;
    } else if (files && files.length > 1) {
      label = files.length + ' files selected';
    }
    $(this).next('.uploadFile__label').text(label);
  });

  $(document).on('dragenter', function (event) {
    event.preventDefault();
    dragDepth += 1;
    $zone.addClass('is-dragover');
  });
  $(document).on('dragleave', function (event) {
    event.preventDefault();
    dragDepth -= 1;
    if (dragDepth <= 0) {
      dragDepth = 0;
      $zone.removeClass('is-dragover');
    }
  });
  $(document).on('dragover', function (event) {
    event.preventDefault();
    if (event.originalEvent.dataTransfer) {
      event.originalEvent.dataTransfer.dropEffect = 'copy';
    }
  });
  $(document).on('drop', function (event) {
    event.preventDefault();
    dragDepth = 0;
    $zone.removeClass('is-dragover');
    var dropped = event.originalEvent.dataTransfer && event.originalEvent.dataTransfer.files;
    assignPayableFiles(payableFilesFrom(dropped));
  });

  $('#download-payables-csv').on('click', function () {
    var payload = document.getElementById('payables-csv');
    if (!payload) {
      return;
    }
    downloadText('payables.csv', payload.textContent, 'text/csv');
  });
});
